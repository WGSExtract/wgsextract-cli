//! Saves why a launch failed. An installed Windows app has no console, so without this the only
//! explanation (Tauri's panic message on stderr) is lost.

use std::{
    error::Error,
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
};

use tauri::{App, Manager, Runtime};

use crate::{backend::BackendProcess, menu::app_name};

const LOG_FILE_NAME: &str = "startup-error.log";
/// HRESULT_FROM_WIN32(ERROR_INVALID_WINDOW_HANDLE): WebView2's answer when the window it is given
/// isn't on a desktop it can use.
const INVALID_WINDOW_HANDLE: &str = "0x80070578";
/// The app's API token is 64 hex digits; no error code is this long.
const SECRET_HEX_DIGITS: usize = 32;

/// What a Rust program that panics exits with, as Tauri does when setup fails.
const EXIT_CODE: i32 = 101;

/// Wraps the app's setup: when it fails, saves the reason in the app's log folder, stops the backend
/// it started and calls `exit`. Tauri would panic on the error instead, but on Windows its event loop
/// passes a panic on only when another message arrives, and before there is a window none does, so
/// the app would stay behind unseen.
pub(crate) fn recording<R: Runtime>(
    daemon_path: Option<&Path>,
    exit: impl FnOnce(i32) + Send + 'static,
    setup: impl FnOnce(&mut App<R>) -> Result<(), Box<dyn Error>> + Send + 'static,
) -> impl FnOnce(&mut App<R>) -> Result<(), Box<dyn Error>> + Send + 'static {
    let daemon_path = daemon_path.map(|path| path.display().to_string());
    move |app| {
        let Err(error) = setup(app) else {
            return Ok(());
        };
        // Not eprintln, whose panic when stderr can't be written to would keep the app from ending.
        let mut stderr = io::stderr();
        let _ = writeln!(stderr, "Failed to set up the app: {error}");
        let reason = without_private_details(&error.to_string(), daemon_path.as_deref());
        let report = describe(
            &app_name(app),
            &app.package_info().version.to_string(),
            &reason,
            has_interactive_desktop(),
        );
        let _ = match save(app, &report) {
            Ok(path) => writeln!(stderr, "The reason is saved in {}", path.display()),
            Err(error) => writeln!(stderr, "Could not save the reason: {error}"),
        };
        if let Some(backend) = app.try_state::<BackendProcess>() {
            backend.terminate();
        }
        exit(EXIT_CODE);
        Err(error)
    }
}

fn save<R: Runtime>(app: &App<R>, report: &str) -> Result<PathBuf, Box<dyn Error>> {
    let directory = app.path().app_log_dir()?;
    write_report(&directory, report).map_err(Into::into)
}

/// Replaces the last failure's report. A later successful launch leaves it, so it can still be read.
fn write_report(directory: &Path, report: &str) -> io::Result<PathBuf> {
    fs::create_dir_all(directory)?;
    let path = directory.join(LOG_FILE_NAME);
    fs::write(&path, report)?;
    Ok(path)
}

fn describe(
    name: &str,
    version: &str,
    reason: &str,
    has_interactive_desktop: Option<bool>,
) -> String {
    let mut report = format!(
        "{name} {version} ({} {}) could not start.\n\nReason: {reason}\n",
        std::env::consts::OS,
        std::env::consts::ARCH
    );
    if has_interactive_desktop == Some(false) && reason.contains(INVALID_WINDOW_HANDLE) {
        report.push_str(
            "\nThis launch had no interactive desktop, so Windows could not show the app's window. \
             That happens when a service, a remote command session or a scheduled task that runs \
             whether or not you are signed in starts the app. Sign in to Windows and open the app \
             from the Start menu.\n",
        );
    }
    report.push_str(
        "\nIf the local server had started, its own output is in backend.log in this folder.\n",
    );
    report
}

/// Whether this process can show windows: Windows gives services, remote command sessions and
/// background tasks a window station that isn't visible. None when that can't be told.
#[cfg(windows)]
fn has_interactive_desktop() -> Option<bool> {
    use windows_sys::Win32::System::StationsAndDesktops::{
        GetProcessWindowStation, GetUserObjectInformationW, UOI_FLAGS, USEROBJECTFLAGS,
    };
    const WSF_VISIBLE: u32 = 1;

    let mut flags = USEROBJECTFLAGS {
        fInherit: 0,
        fReserved: 0,
        dwFlags: 0,
    };
    // SAFETY: the process's own window station handle isn't ours to close, and `flags` outlives the
    // call, which writes at most the size it is given.
    let read = unsafe {
        GetUserObjectInformationW(
            GetProcessWindowStation(),
            UOI_FLAGS,
            (&mut flags as *mut USEROBJECTFLAGS).cast(),
            std::mem::size_of::<USEROBJECTFLAGS>() as u32,
            std::ptr::null_mut(),
        )
    };
    (read != 0).then_some(flags.dwFlags & WSF_VISIBLE != 0)
}

#[cfg(not(windows))]
fn has_interactive_desktop() -> Option<bool> {
    None
}

/// Error text can quote a path, which often holds a person's name, so none is saved, nor anything
/// that could be a token. `daemon_path` is the `--daemon-path` given, which may be relative.
fn without_private_details(reason: &str, daemon_path: Option<&str>) -> String {
    let reason = match daemon_path.filter(|path| !path.is_empty()) {
        Some(path) => reason.replace(path, "<path>"),
        None => reason.to_string(),
    };
    reason
        .lines()
        .map(|line| without_long_hex(&without_absolute_paths(line)))
        .collect::<Vec<_>>()
        .join("\n")
}

/// Replaces each absolute path, up to its closing quote or, as an unquoted path can hold spaces, to
/// the end of the line.
fn without_absolute_paths(line: &str) -> String {
    let mut kept = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(next) = rest.chars().next() {
        let before = kept.chars().next_back();
        if !starts_absolute_path(before, rest) {
            kept.push(next);
            rest = &rest[next.len_utf8()..];
            continue;
        }
        kept.push_str("<path>");
        rest = match before.filter(|quote| matches!(quote, '"' | '\'' | '`')) {
            Some(quote) => rest.find(quote).map_or("", |end| &rest[end..]),
            None => "",
        };
    }
    kept
}

fn starts_absolute_path(before: Option<char>, text: &str) -> bool {
    if before.is_some_and(|ch| ch.is_alphanumeric() || matches!(ch, '/' | '\\' | '.' | '<' | '_')) {
        return false;
    }
    let bytes = text.as_bytes();
    let is_separator = |index: usize| matches!(bytes.get(index), Some(b'/' | b'\\'));
    let drive = bytes[0].is_ascii_alphabetic() && bytes.get(1) == Some(&b':') && is_separator(2);
    let home = bytes[0] == b'~' && is_separator(1);
    // The `//` of http://127.0.0.1 is no path.
    let root = is_separator(0) && !(before == Some(':') && text.starts_with("//"));
    drive || home || root || text.starts_with("file:")
}

fn without_long_hex(line: &str) -> String {
    line.split_inclusive(|ch: char| !ch.is_ascii_hexdigit())
        .map(|part| {
            let digits = part.trim_end_matches(|ch: char| !ch.is_ascii_hexdigit());
            if digits.len() >= SECRET_HEX_DIGITS {
                format!("<removed>{}", &part[digits.len()..])
            } else {
                part.to_string()
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::Read,
        net::TcpListener,
        process::{Command, Stdio},
        sync::mpsc,
        thread,
        time::Duration,
    };
    use tauri::{
        test::{mock_builder, mock_context, noop_assets, MockRuntime},
        utils::config::AppDirectoriesOverride,
    };

    const WEBVIEW_FAILURE: &str = "runtime error: failed to create webview: WebView2 error: \
        WindowsError(Error { code: HRESULT(0x80070578), message: \"Invalid window handle.\" })";

    fn app_in(directory: &Path, backend: BackendProcess) -> App<MockRuntime> {
        let mut context = mock_context(noop_assets());
        context.config_mut().app.app_directories_override =
            Some(AppDirectoriesOverride::Root(directory.to_path_buf()));
        mock_builder().manage(backend).build(context).unwrap()
    }

    #[test]
    fn issue_3008_failed_setup_saves_the_reason_and_stops_the_backend() {
        let directory = tempfile::tempdir().unwrap();
        // Reads until its input closes, which stands for the backend's own shutdown when asked for it.
        let mut command = Command::new(if cfg!(windows) { "findstr" } else { "grep" });
        command
            .arg("anything")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let (backend, stdin, mut stdout) =
            BackendProcess::running(command, listener.local_addr().unwrap().port());
        thread::spawn(move || {
            let _connection = listener.accept();
            drop(stdin);
        });
        let mut app = app_in(directory.path(), backend);

        let (send_exit, receive_exit) = mpsc::channel();
        let exit = move |code| send_exit.send(code).unwrap();

        let result = recording(None, exit, |_| Err(WEBVIEW_FAILURE.into()))(&mut app);

        assert_eq!(result.unwrap_err().to_string(), WEBVIEW_FAILURE);
        assert_eq!(receive_exit.try_recv(), Ok(101));
        let report = fs::read_to_string(directory.path().join("logs").join(LOG_FILE_NAME)).unwrap();
        assert!(report.contains(WEBVIEW_FAILURE), "{report}");
        // The backend's output ends once it, holding the other end, is gone.
        let (send, receive) = mpsc::channel();
        thread::spawn(move || send.send(stdout.read_to_end(&mut Vec::new()).is_ok()));
        assert_eq!(receive.recv_timeout(Duration::from_secs(3)), Ok(true));
    }

    #[test]
    fn issue_3008_successful_setup_saves_nothing() {
        let directory = tempfile::tempdir().unwrap();
        let mut app = app_in(directory.path(), BackendProcess::new());

        recording(None, |_| panic!("exited"), |_| Ok(()))(&mut app).unwrap();

        assert!(!directory.path().join("logs").exists());
    }

    #[test]
    fn issue_3008_blames_the_desktop_only_when_it_is_the_cause() {
        let blames = |reason: &str, desktop: Option<bool>| {
            describe("WGSExtract", "1.2.3", reason, desktop).contains("no interactive desktop")
        };

        assert!(blames(WEBVIEW_FAILURE, Some(false)));
        assert!(!blames(WEBVIEW_FAILURE, Some(true)));
        assert!(!blames(WEBVIEW_FAILURE, None));
        assert!(!blames("WebUI backend exited during startup", Some(false)));
    }

    #[test]
    fn issue_3008_reports_hold_no_paths_or_tokens() {
        let token = crate::random_token(32).unwrap();
        for (reason, expected) in [
            (WEBVIEW_FAILURE.to_string(), WEBVIEW_FAILURE),
            (
                r"Bundle root not found: C:\People\Jane Doe\app (os error 3)".to_string(),
                "Bundle root not found: <path>",
            ),
            (
                r#"open "C:\\People\\Jane Doe\\x": denied, then '/data/jane/y' failed"#.to_string(),
                r#"open "<path>": denied, then '<path>' failed"#,
            ),
            (r"no \\server\jane or ~/jane".to_string(), "no <path>"),
            ("file:///data/jane/x".to_string(), "<path>"),
            (
                "Daemon binary not found: Jane Doe/wgsextractd".to_string(),
                "Daemon binary not found: <path>",
            ),
            (
                format!("http://127.0.0.1:49152 refused {token}."),
                "http://127.0.0.1:49152 refused <removed>.",
            ),
        ] {
            assert_eq!(
                without_private_details(&reason, Some("Jane Doe/wgsextractd")),
                expected
            );
        }
    }
}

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
/// The app's own startup errors that can be saved as they are. Error text can quote a path, which often holds a
/// person's name, or a token, so nothing after one of these is saved, and no other text.
const KNOWN_FAILURES: [&str; 11] = [
    "Bundle root not found",
    "Bundled wgsextractd binary not found",
    "Backend process lock was poisoned",
    "Could not place the backend in a job object",
    "Could not resolve source repository root",
    "Daemon binary is not a file",
    "Daemon binary not found",
    "Daemon binary path must be absolute",
    "Timed out waiting for the WebUI backend to report its port",
    "WebUI backend exited during startup",
    "WebUI backend is already running",
];

/// What a Rust program that panics exits with, as Tauri does when setup fails.
const EXIT_CODE: i32 = 101;

/// Wraps the app's setup: when it fails, saves the reason in the app's log folder, stops the backend
/// it started and calls `exit`. Tauri would panic on the error instead, but on Windows its event loop
/// passes a panic on only when another message arrives, and before there is a window none does, so
/// the app would stay behind unseen.
pub(crate) fn recording<R: Runtime>(
    exit: impl FnOnce(i32) + Send + 'static,
    setup: impl FnOnce(&mut App<R>) -> Result<(), Box<dyn Error>> + Send + 'static,
) -> impl FnOnce(&mut App<R>) -> Result<(), Box<dyn Error>> + Send + 'static {
    move |app| {
        let Err(error) = setup(app) else {
            return Ok(());
        };
        // Not eprintln, whose panic when stderr can't be written to would keep the app from ending.
        let mut stderr = io::stderr();
        let _ = writeln!(stderr, "Failed to set up the app: {error}");
        let report = describe(
            &app_name(app),
            &app.package_info().version.to_string(),
            &failure_category(error.as_ref()),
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

/// What failed, without anything from the error's text that isn't known to be free of private details.
fn failure_category(error: &(dyn Error + 'static)) -> String {
    let text = error.to_string();
    let known = KNOWN_FAILURES
        .iter()
        .find(|known| text.starts_with(*known))
        .map(|known| known.to_string());
    if let Some(error) = error.downcast_ref::<tauri::Error>() {
        return tauri_category(&format!("{error:?}"));
    }
    if let Some(error) = error.downcast_ref::<io::Error>() {
        let code = error
            .raw_os_error()
            .map_or(String::new(), |code| format!(" (system error {code})"));
        let what = known.unwrap_or_else(|| "System error".to_string());
        return format!("{what}: {:?}{code}", error.kind());
    }
    known.unwrap_or_else(|| "Unexpected error".to_string())
}

fn tauri_category(debug: &str) -> String {
    let code = windows_code(debug).map_or(String::new(), |code| format!(" ({code})"));
    format!("Tauri error {}{code}", variant_names(debug))
}

/// The names that a derived Debug text starts with, such as Runtime(CreateWebview(...: an error's kind, before
/// any of its values.
fn variant_names(debug: &str) -> String {
    let end = debug
        .find(|ch: char| !(ch.is_ascii_alphanumeric() || ch == '('))
        .unwrap_or(debug.len());
    debug[..end]
        .split('(')
        .filter(|name| name.starts_with(|ch: char| ch.is_ascii_uppercase()))
        .collect::<Vec<_>>()
        .join(" > ")
}

/// The first HRESULT(0x........) in a Debug text.
fn windows_code(debug: &str) -> Option<String> {
    let code = debug.split_once("HRESULT(0x")?.1.get(..8)?;
    code.chars()
        .all(|ch| ch.is_ascii_hexdigit())
        .then(|| format!("HRESULT 0x{}", code.to_ascii_uppercase()))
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

    /// What Tauri's error is in a session without an interactive desktop, as Debug text.
    const WEBVIEW_FAILURE: &str = r#"Runtime(CreateWebview(WebView2Error(WindowsError(Error { code: HRESULT(0x80070578), message: "Invalid window handle for C:\Jane Doe." }))))"#;
    const WEBVIEW_CATEGORY: &str = "Tauri error Runtime > CreateWebview > WebView2Error > \
        WindowsError > Error (HRESULT 0x80070578)";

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

        let result = recording(exit, |_| Err("Bundle root not found: Jane Doe".into()))(&mut app);

        assert!(result.is_err());
        assert_eq!(receive_exit.try_recv(), Ok(101));
        let report = fs::read_to_string(directory.path().join("logs").join(LOG_FILE_NAME)).unwrap();
        assert!(report.contains("Bundle root not found"), "{report}");
        assert!(!report.contains("Jane"), "{report}");
        // The backend's output ends once it, holding the other end, is gone.
        let (send, receive) = mpsc::channel();
        thread::spawn(move || send.send(stdout.read_to_end(&mut Vec::new()).is_ok()));
        assert_eq!(receive.recv_timeout(Duration::from_secs(3)), Ok(true));
    }

    #[test]
    fn issue_3008_successful_setup_saves_nothing() {
        let directory = tempfile::tempdir().unwrap();
        let mut app = app_in(directory.path(), BackendProcess::new());

        recording(|_| panic!("exited"), |_| Ok(()))(&mut app).unwrap();

        assert!(!directory.path().join("logs").exists());
    }

    #[test]
    fn issue_3008_blames_the_desktop_only_when_it_is_the_cause() {
        let blames = |reason: &str, desktop: Option<bool>| {
            describe("WGSExtract", "1.2.3", reason, desktop).contains("no interactive desktop")
        };

        assert!(blames(WEBVIEW_CATEGORY, Some(false)));
        assert!(!blames(WEBVIEW_CATEGORY, Some(true)));
        assert!(!blames(WEBVIEW_CATEGORY, None));
        assert!(!blames("WebUI backend exited during startup", Some(false)));
    }

    #[test]
    fn issue_3008_reports_hold_categories_and_no_paths_or_tokens() {
        let token = crate::random_token(32).unwrap();
        let cases: [(Box<dyn Error>, &str); 7] = [
            // WGSEXTRACT_GUI_BUNDLE or WGSEXTRACT_GUI_REPO_ROOT in a debug build, and --daemon-path, can be relative.
            (
                r"Bundle root not found: Jane Doe\Genomes".into(),
                "Bundle root not found",
            ),
            (
                "Bundled wgsextractd binary not found under Jane Doe/src (run `npm`)".into(),
                "Bundled wgsextractd binary not found",
            ),
            (
                "Daemon binary not found: Jane Doe/wgsextractd".into(),
                "Daemon binary not found",
            ),
            (
                format!("Jane Doe/x refused {token}").into(),
                "Unexpected error",
            ),
            (
                io::Error::new(io::ErrorKind::PermissionDenied, "Jane Doe/x").into(),
                "System error: PermissionDenied",
            ),
            (
                io::Error::other("Could not place the backend in a job object: Jane Doe").into(),
                "Could not place the backend in a job object: Other",
            ),
            (
                tauri::Error::InvalidWebviewUrl("Jane Doe").into(),
                "Tauri error InvalidWebviewUrl",
            ),
        ];
        for (error, expected) in cases {
            assert_eq!(failure_category(error.as_ref()), expected);
        }
        assert_eq!(tauri_category(WEBVIEW_FAILURE), WEBVIEW_CATEGORY);
        let system = io::Error::from_raw_os_error(2);
        assert_eq!(
            failure_category(&system),
            "System error: NotFound (system error 2)"
        );
    }
}

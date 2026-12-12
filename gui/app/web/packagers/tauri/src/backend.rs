//! Launches the WebUI backend (Node by default, or optional `wgsextractd`) and owns its lifetime.

use std::{
    env, fs,
    io::{Read, Write},
    net::TcpStream,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

use crate::{child_process_path, AppPaths};

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const STARTUP_TIMEOUT: Duration = Duration::from_secs(15);
/// Node escalates its own process trees to SIGKILL after 3 s, so this leaves it time to finish.
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(5);

pub(crate) struct BackendLaunch<'a> {
    pub paths: &'a AppPaths,
    pub picker_port: u16,
    pub application_name: &'a str,
    pub application_version: &'a str,
    pub api_token: &'a str,
    pub ui_override: Option<&'static str>,
    /// Optional `wgsextractd` binary path; when `None`, launches the default Node backend.
    pub daemon_path: Option<&'a Path>,
    /// Persisted app-wide settings.json path shared with Node and Tauri's updater.
    pub app_settings_file: Option<&'a Path>,
    /// Resolved users workspace directory matching Node's `resolveUsersWorkspaceRoot`.
    pub workspace_dir: Option<&'a Path>,
}

const DAEMON_BINARY_NAME: &str = if cfg!(windows) {
    "wgsextractd.exe"
} else {
    "wgsextractd"
};

const DEV_APP_DATA_NAME: &str = "WGSExtract-gui-dev";

/// Resolves an explicit `--daemon-path` / `--daemon=` against the launcher's working
/// directory into an absolute canonical path so changing `Command::current_dir` never
/// executes a different binary or triggers a bare-name PATH lookup.
pub(crate) fn resolve_explicit_daemon_path(
    path: &Path,
    launch_cwd: &Path,
) -> Result<PathBuf, String> {
    let candidate = if path.is_absolute() {
        path.to_path_buf()
    } else {
        launch_cwd.join(path)
    };
    let resolved = fs::canonicalize(&candidate)
        .map_err(|_| format!("Daemon binary not found: {}", path.display()))?;
    if !resolved.is_file() {
        return Err(format!("Daemon binary is not a file: {}", path.display()));
    }
    Ok(resolved)
}

/// Searches bundled resource and sidecar locations for an optional `wgsextractd` binary
/// and returns an absolute path.
pub(crate) fn resolve_bundled_daemon_path(
    repo_root: &Path,
    current_exe: Option<&Path>,
) -> Option<PathBuf> {
    let mut candidates = vec![
        repo_root.join("daemon").join(DAEMON_BINARY_NAME),
        repo_root.join(DAEMON_BINARY_NAME),
    ];
    if let Some(exe_dir) = current_exe.and_then(Path::parent) {
        candidates.push(exe_dir.join(DAEMON_BINARY_NAME));
    }
    candidates
        .into_iter()
        .find(|path| path.is_file())
        .map(|path| fs::canonicalize(&path).unwrap_or(path))
}

fn safe_path_component(value: &str) -> String {
    let sanitized: String = value
        .encode_utf16()
        .map(|unit| {
            char::from_u32(u32::from(unit))
                .filter(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'))
                .unwrap_or('-')
        })
        .collect();
    let trimmed = sanitized.trim_matches(['.', '-']);
    if trimmed.is_empty() {
        "bundle".to_string()
    } else {
        trimmed.to_string()
    }
}

fn strip_jsonc_comments(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut chars = input.chars().peekable();
    let mut in_string = false;
    let mut escaped = false;
    while let Some(ch) = chars.next() {
        if in_string {
            out.push(ch);
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
            continue;
        }
        if ch == '"' {
            in_string = true;
            out.push(ch);
            continue;
        }
        if ch == '/' {
            match chars.peek().copied() {
                Some('/') => {
                    chars.next();
                    for next in chars.by_ref() {
                        if next == '\n' {
                            out.push('\n');
                            break;
                        }
                    }
                    continue;
                }
                Some('*') => {
                    chars.next();
                    while let Some(next) = chars.next() {
                        if next == '*' && chars.peek() == Some(&'/') {
                            chars.next();
                            break;
                        }
                        if next == '\n' {
                            out.push('\n');
                        }
                    }
                    continue;
                }
                _ => {}
            }
        }
        out.push(ch);
    }
    out
}

fn declared_default_users_workspace_folder(declared: &str) -> Option<&str> {
    let name = declared.trim().strip_prefix("~/")?;
    let mut chars = name.chars();
    let first = chars.next()?;
    if !(first.is_ascii_alphanumeric() || first == '_') {
        return None;
    }
    if !chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-')) {
        return None;
    }
    Some(name)
}

fn bundle_setting_path(
    settings: &serde_json::Value,
    key: &str,
    bundle_key: &str,
) -> Option<PathBuf> {
    let raw = settings.get(key)?.as_object()?.get(bundle_key)?.as_str()?;
    let candidate = PathBuf::from(raw);
    if candidate.is_absolute() {
        Some(candidate)
    } else {
        None
    }
}

/// Resolves the active users workspace directory for `bundle_root` using the same
/// precedence and `settings.json` keys as Node's `resolveUsersWorkspaceRoot`.
pub(crate) fn resolve_users_workspace_dir(
    bundle_root: &Path,
    app_settings_file: &Path,
    app_data_name: &str,
    home_dir: Option<&Path>,
) -> PathBuf {
    let Some(home) = home_dir else {
        return bundle_root.to_path_buf();
    };
    let manifest_raw = match fs::read_to_string(bundle_root.join("manifest.json")) {
        Ok(raw) => raw,
        Err(_) => return bundle_root.to_path_buf(),
    };
    let manifest: serde_json::Value =
        match serde_json::from_str(&strip_jsonc_comments(&manifest_raw)) {
            Ok(val) => val,
            Err(_) => return bundle_root.to_path_buf(),
        };
    let Some(declared_raw) = manifest
        .get("defaultUsersWorkspace")
        .and_then(serde_json::Value::as_str)
    else {
        return bundle_root.to_path_buf();
    };
    let Some(base_folder) = declared_default_users_workspace_folder(declared_raw) else {
        return bundle_root.to_path_buf();
    };
    let safe_app = safe_path_component(app_data_name);
    let default_folder = if safe_app == DEV_APP_DATA_NAME {
        format!("{base_folder}-dev")
    } else {
        base_folder.to_string()
    };
    let declared = home.join(default_folder);

    let bundle_key = manifest
        .get("id")
        .and_then(serde_json::Value::as_str)
        .map(safe_path_component);

    if let Ok(settings_raw) = fs::read_to_string(app_settings_file) {
        if let Ok(settings) = serde_json::from_str::<serde_json::Value>(&settings_raw) {
            if settings.is_object() {
                if let Some(ref key) = bundle_key {
                    if let Some(chosen) = bundle_setting_path(&settings, "usersWorkspaces", key) {
                        return chosen;
                    }
                    if let Some(legacy_dir) = settings
                        .get("bundleWorkspacesDirectory")
                        .and_then(serde_json::Value::as_str)
                    {
                        let legacy_path = PathBuf::from(legacy_dir);
                        if legacy_path.is_absolute() {
                            return legacy_path.join(key);
                        }
                    }
                    if let Some(recorded) =
                        bundle_setting_path(&settings, "defaultUsersWorkspaceRoots", key)
                    {
                        return recorded;
                    }
                    if let Some(legacy_default) =
                        bundle_setting_path(&settings, "defaultWorkspaceRoots", key)
                    {
                        return legacy_default;
                    }
                }
            }
        }
    }

    declared
}

fn apply_backend_env(command: &mut Command, launch: &BackendLaunch<'_>, port_file: &Path) {
    // Secrets and ports go through the environment, never argv (which other users can list).
    command
        .env("GFC_API_TOKEN", launch.api_token)
        .env("GFC_PORT_FILE", port_file)
        .env("GFC_PARENT_PID", std::process::id().to_string())
        .env("WGSEXTRACT_GUI_APP_DATA_NAME", &launch.paths.app_data_name)
        .env("WGSEXTRACT_GUI_APPLICATION_NAME", launch.application_name)
        .env(
            "WGSEXTRACT_GUI_APPLICATION_VERSION",
            launch.application_version,
        )
        .env("GFC_NATIVE_PICKER_PORT", launch.picker_port.to_string())
        .stdin(Stdio::null());
    if let Some(ui) = launch.ui_override {
        command.args(["--ui", ui]);
    }
}

fn build_node_command(
    launch: &BackendLaunch<'_>,
    port_file: &Path,
) -> Result<Command, Box<dyn std::error::Error>> {
    let mut command = Command::new(&launch.paths.node_path);
    command
        .current_dir(child_process_path(&launch.paths.repo_root))
        .arg(child_process_path(&launch.paths.server_script))
        // Keep the primary desktop listener loopback-only for the Tauri webview and API token;
        // when [remote_access] is enabled, the Node backend opens a separate all-interfaces
        // remote listener on server.remote_port (or the next free port) and closes it on disable/shutdown.
        .args(["--port", "0", "--host", "127.0.0.1", "--bundle"])
        .arg(child_process_path(&launch.paths.bundle_root));
    apply_backend_env(&mut command, launch, port_file);
    #[cfg(target_os = "macos")]
    command
        .arg("--network-cost-executable")
        .arg(env::current_exe()?);
    Ok(command)
}

fn build_daemon_command(
    daemon_path: &Path,
    launch: &BackendLaunch<'_>,
    port_file: &Path,
) -> Result<Command, Box<dyn std::error::Error>> {
    if !daemon_path.is_absolute() {
        return Err(format!(
            "Daemon binary path must be absolute: {}",
            daemon_path.display()
        )
        .into());
    }
    let mut command = Command::new(child_process_path(daemon_path));
    command
        .current_dir(child_process_path(&launch.paths.repo_root))
        .args(["--port", "0", "--host", "127.0.0.1", "--bundle"])
        .arg(child_process_path(&launch.paths.bundle_root))
        .arg("--picker-port")
        .arg(launch.picker_port.to_string())
        .arg("--manage-job-server");
    if let Some(workspace_dir) = launch.workspace_dir {
        command
            .arg("--workspace-dir")
            .arg(child_process_path(workspace_dir));
    }
    if let Some(app_settings_file) = launch.app_settings_file {
        command
            .arg("--app-settings-file")
            .arg(child_process_path(app_settings_file));
        if let Some(app_support_dir) = app_settings_file.parent() {
            command
                .arg("--app-support-dir")
                .arg(child_process_path(app_support_dir));
        }
    }
    for (flag, rel) in [
        ("--next-dir", "app/dist/next"),
        ("--classic-web-dir", "app/web"),
        ("--classic-dist-dir", "app/dist"),
        ("--resources-dir", "resources"),
    ] {
        let dir = launch.paths.repo_root.join(rel);
        if dir.is_dir() {
            command.arg(flag).arg(child_process_path(&dir));
        }
    }
    apply_backend_env(&mut command, launch, port_file);
    Ok(command)
}

fn build_backend_command(
    launch: &BackendLaunch<'_>,
    port_file: &Path,
) -> Result<Command, Box<dyn std::error::Error>> {
    match launch.daemon_path {
        Some(daemon_path) => build_daemon_command(daemon_path, launch, port_file),
        None => build_node_command(launch, port_file),
    }
}

struct BackendState {
    process: BackendChild,
    port: u16,
    api_token: String,
}

struct BackendChild {
    child: Child,
    /// Every process the backend starts inherits this job; closing it (even if this app crashes) kills them all.
    #[cfg(windows)]
    job: Option<job::KillOnCloseJob>,
}

impl BackendChild {
    fn spawn(mut command: Command) -> std::io::Result<Self> {
        #[cfg(unix)]
        command.process_group(0);
        #[cfg(windows)]
        command.creation_flags(CREATE_NO_WINDOW);
        let process = Self {
            child: command.spawn()?,
            #[cfg(windows)]
            job: None,
        };
        #[cfg(windows)]
        let process = {
            let mut process = process;
            process.job = Some(job::KillOnCloseJob::containing(&process.child).map_err(
                |error| {
                    std::io::Error::new(
                        error.kind(),
                        format!("Could not place the backend in a job object: {error}"),
                    )
                },
            )?);
            process
        };
        Ok(process)
    }

    #[cfg(unix)]
    fn has_exited(&mut self) -> std::io::Result<bool> {
        // Keep the leader's PID reserved until Drop signals its group.
        // SAFETY: waitid writes to local storage and only checks our child.
        unsafe {
            let mut info: libc::siginfo_t = std::mem::zeroed();
            if libc::waitid(
                libc::P_PID,
                self.child.id() as libc::id_t,
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            ) == -1
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(info.si_pid() != 0)
        }
    }

    #[cfg(not(unix))]
    fn has_exited(&mut self) -> std::io::Result<bool> {
        self.child.try_wait().map(|status| status.is_some())
    }

    #[cfg(unix)]
    fn signal_group(&self, signal: libc::c_int) {
        // SAFETY: spawn made this unreaped child's PID its process-group ID.
        unsafe {
            libc::kill(-(self.child.id() as libc::pid_t), signal);
        }
    }
}

impl Drop for BackendChild {
    fn drop(&mut self) {
        #[cfg(unix)]
        self.signal_group(libc::SIGKILL);
        #[cfg(windows)]
        drop(self.job.take());
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct StartupPortFile(PathBuf);

impl Drop for StartupPortFile {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

pub(crate) struct BackendProcess(Arc<Mutex<Option<BackendState>>>);

impl BackendProcess {
    pub(crate) fn new() -> Self {
        Self(Arc::new(Mutex::new(None)))
    }

    /// Starts Node on an OS-assigned port and waits until it reports that port.
    pub(crate) fn launch(
        &self,
        launch: BackendLaunch<'_>,
    ) -> Result<(u32, u16), Box<dyn std::error::Error>> {
        let mut state = self
            .0
            .lock()
            .map_err(|_| "Backend process lock was poisoned")?;
        if state.is_some() {
            return Err("WebUI backend is already running".into());
        }
        let port_file = StartupPortFile(env::temp_dir().join(format!(
            "gfc-backend-{}-{}.port",
            std::process::id(),
            crate::random_token(8)?
        )));
        let mut command = build_backend_command(&launch, &port_file.0)?;
        match backend_log(launch.paths.backend_log.as_deref()) {
            Some((stdout, stderr)) => command.stdout(stdout).stderr(stderr),
            None => command.stdout(Stdio::null()).stderr(Stdio::null()),
        };
        let (process, port) = start_backend(command, port_file)?;
        let pid = process.child.id();
        *state = Some(BackendState {
            process,
            port,
            api_token: launch.api_token.to_string(),
        });
        Ok((pid, port))
    }

    pub(crate) fn terminate(&self) {
        let Ok(mut state) = self.0.lock() else {
            return;
        };
        let Some(mut state) = state.take() else {
            return;
        };
        let _ = request_backend_shutdown(state.port, &state.api_token);
        let deadline = Instant::now() + SHUTDOWN_TIMEOUT;
        while Instant::now() < deadline {
            match state.process.has_exited() {
                Ok(false) => thread::sleep(Duration::from_millis(50)),
                _ => break,
            }
        }
    }

    #[cfg(unix)]
    pub(crate) fn signal_group_on_exit(&self) {
        if let Ok(state) = self.0.try_lock() {
            if let Some(state) = state.as_ref() {
                state.process.signal_group(libc::SIGTERM);
            }
        }
    }
}

impl Drop for BackendProcess {
    fn drop(&mut self) {
        self.terminate();
    }
}

/// A new log each launch, holding the backend's stdout and stderr.
fn backend_log(path: Option<&std::path::Path>) -> Option<(Stdio, Stdio)> {
    let path = path?;
    fs::create_dir_all(path.parent()?).ok()?;
    let file = fs::File::create(path).ok()?;
    let stderr = file.try_clone().ok()?;
    Some((Stdio::from(file), Stdio::from(stderr)))
}

fn start_backend(
    command: Command,
    port_file: StartupPortFile,
) -> Result<(BackendChild, u16), Box<dyn std::error::Error>> {
    let mut process = BackendChild::spawn(command)?;
    let port = wait_for_port_file(&port_file.0, &mut process)?;
    Ok((process, port))
}

fn wait_for_port_file(
    port_file: &Path,
    process: &mut BackendChild,
) -> Result<u16, Box<dyn std::error::Error>> {
    let deadline = Instant::now() + STARTUP_TIMEOUT;
    while Instant::now() < deadline {
        if process.has_exited()? {
            return Err("WebUI backend exited during startup".into());
        }
        if let Ok(contents) = fs::read_to_string(port_file) {
            if let Ok(port) = contents.trim().parse::<u16>() {
                return Ok(port);
            }
        }
        thread::sleep(Duration::from_millis(25));
    }
    Err("Timed out waiting for the WebUI backend to report its port".into())
}

fn request_backend_shutdown(port: u16, api_token: &str) -> bool {
    let Ok(mut stream) = TcpStream::connect(("127.0.0.1", port)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(750)));
    let body = "{}";
    let request = format!(
        "POST /api/shutdown HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-GFC-Token: {api_token}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = [0; 64];
    let Ok(count) = stream.read(&mut response) else {
        return false;
    };
    response[..count].starts_with(b"HTTP/1.1 200")
}

#[cfg(test)]
mod command_tests {
    use super::*;
    use std::collections::BTreeMap;

    struct TempDirGuard(PathBuf);

    impl TempDirGuard {
        fn new(label: &str) -> Self {
            let dir = env::temp_dir().join(format!(
                "gfc-backend-test-{label}-{}-{}",
                std::process::id(),
                crate::random_token(6).unwrap()
            ));
            fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for TempDirGuard {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn command_args(command: &Command) -> Vec<String> {
        command
            .get_args()
            .map(|arg| arg.to_string_lossy().into_owned())
            .collect()
    }

    fn command_envs(command: &Command) -> BTreeMap<String, String> {
        command
            .get_envs()
            .filter_map(|(k, v)| {
                v.map(|val| {
                    (
                        k.to_string_lossy().into_owned(),
                        val.to_string_lossy().into_owned(),
                    )
                })
            })
            .collect()
    }

    fn sample_paths(repo_root: &Path) -> AppPaths {
        AppPaths {
            repo_root: repo_root.to_path_buf(),
            node_path: "/opt/node/bin/node".to_string(),
            server_script: repo_root.join("app/dist/web/src/server/main.js"),
            bundle_root: repo_root.join("examples/EmbeddedBundle"),
            app_data_name: "WGSExtract-gui-test".to_string(),
            backend_log: None,
            daemon_path: None,
        }
    }

    #[test]
    fn default_launch_uses_node_and_keeps_api_token_out_of_argv() {
        let tmp = TempDirGuard::new("node-cmd");
        let paths = sample_paths(&tmp.0);
        let port_file = tmp.0.join("backend.port");
        let token = "secret-desktop-token-0123456789abcdef";
        let launch = BackendLaunch {
            paths: &paths,
            picker_port: 43210,
            application_name: "WGS Extract GUI",
            application_version: "1.2.3",
            api_token: token,
            ui_override: Some("next"),
            daemon_path: None,
            app_settings_file: None,
            workspace_dir: None,
        };

        let command = build_backend_command(&launch, &port_file).unwrap();
        assert_eq!(
            command.get_program().to_string_lossy(),
            "/opt/node/bin/node"
        );
        let args = command_args(&command);
        assert_eq!(args[0], child_process_path(&paths.server_script));
        assert!(args.windows(2).any(|w| w == ["--port", "0"]));
        assert!(args.windows(2).any(|w| w == ["--host", "127.0.0.1"]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--bundle", &child_process_path(&paths.bundle_root)]));
        assert!(args.windows(2).any(|w| w == ["--ui", "next"]));
        assert!(!args.iter().any(|arg| arg.contains(token)));

        let envs = command_envs(&command);
        assert_eq!(envs.get("GFC_API_TOKEN").map(String::as_str), Some(token));
        assert_eq!(
            envs.get("GFC_PORT_FILE").map(String::as_str),
            Some(port_file.to_string_lossy().as_ref())
        );
        assert_eq!(
            envs.get("GFC_NATIVE_PICKER_PORT").map(String::as_str),
            Some("43210")
        );
        assert_eq!(
            envs.get("WGSEXTRACT_GUI_APP_DATA_NAME").map(String::as_str),
            Some("WGSExtract-gui-test")
        );
        assert_eq!(
            envs.get("WGSEXTRACT_GUI_APPLICATION_NAME")
                .map(String::as_str),
            Some("WGS Extract GUI")
        );
        assert_eq!(
            envs.get("WGSEXTRACT_GUI_APPLICATION_VERSION")
                .map(String::as_str),
            Some("1.2.3")
        );
    }

    #[test]
    fn daemon_launch_builds_wgsextractd_argv_env_and_optional_asset_dirs() {
        let tmp = TempDirGuard::new("daemon-cmd");
        let next_dir = tmp.0.join("app/dist/next");
        let classic_web_dir = tmp.0.join("app/web");
        let resources_dir = tmp.0.join("resources");
        fs::create_dir_all(&next_dir).unwrap();
        fs::create_dir_all(&classic_web_dir).unwrap();
        fs::create_dir_all(&resources_dir).unwrap();
        // app/dist exists because app/dist/next was created; verify all four present dirs are wired.
        let classic_dist_dir = tmp.0.join("app/dist");

        let daemon_bin = tmp.0.join("daemon").join(DAEMON_BINARY_NAME);
        let paths = sample_paths(&tmp.0);
        let port_file = tmp.0.join("daemon.port");
        let app_support_dir = tmp.0.join("app-support");
        let app_settings_file = app_support_dir.join("settings.json");
        let workspace_dir = tmp.0.join("users-workspace");
        let token = "daemon-secret-token-0123456789abcdef";
        let launch = BackendLaunch {
            paths: &paths,
            picker_port: 49999,
            application_name: "WGS Extract GUI",
            application_version: "2.0.0",
            api_token: token,
            ui_override: Some("classic"),
            daemon_path: Some(&daemon_bin),
            app_settings_file: Some(&app_settings_file),
            workspace_dir: Some(&workspace_dir),
        };

        let command = build_backend_command(&launch, &port_file).unwrap();
        assert_eq!(
            command.get_program().to_string_lossy(),
            child_process_path(&daemon_bin)
        );
        assert_eq!(
            command
                .get_current_dir()
                .map(|p| p.to_string_lossy().into_owned()),
            Some(child_process_path(&paths.repo_root))
        );

        let args = command_args(&command);
        assert!(!args.contains(&child_process_path(&paths.server_script)));
        assert!(args.windows(2).any(|w| w == ["--port", "0"]));
        assert!(args.windows(2).any(|w| w == ["--host", "127.0.0.1"]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--bundle", &child_process_path(&paths.bundle_root)]));
        assert!(args.windows(2).any(|w| w == ["--picker-port", "49999"]));
        assert!(args.iter().any(|arg| arg == "--manage-job-server"));
        assert!(args
            .windows(2)
            .any(|w| w == ["--workspace-dir", &child_process_path(&workspace_dir)]));
        assert!(args.windows(2).any(|w| {
            w == [
                "--app-settings-file",
                &child_process_path(&app_settings_file),
            ]
        }));
        assert!(args
            .windows(2)
            .any(|w| w == ["--app-support-dir", &child_process_path(&app_support_dir)]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--next-dir", &child_process_path(&next_dir)]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--classic-web-dir", &child_process_path(&classic_web_dir)]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--classic-dist-dir", &child_process_path(&classic_dist_dir)]));
        assert!(args
            .windows(2)
            .any(|w| w == ["--resources-dir", &child_process_path(&resources_dir)]));
        assert!(args.windows(2).any(|w| w == ["--ui", "classic"]));
        assert!(!args.iter().any(|arg| arg.contains(token)));

        let envs = command_envs(&command);
        assert_eq!(envs.get("GFC_API_TOKEN").map(String::as_str), Some(token));
        assert_eq!(
            envs.get("GFC_PORT_FILE").map(String::as_str),
            Some(port_file.to_string_lossy().as_ref())
        );
        assert_eq!(
            envs.get("GFC_NATIVE_PICKER_PORT").map(String::as_str),
            Some("49999")
        );
        assert_eq!(
            envs.get("GFC_PARENT_PID").map(String::as_str),
            Some(std::process::id().to_string().as_str())
        );
    }

    #[test]
    fn daemon_launch_omits_missing_asset_directories() {
        let tmp = TempDirGuard::new("daemon-minimal");
        let daemon_bin = tmp.0.join(DAEMON_BINARY_NAME);
        let paths = sample_paths(&tmp.0);
        let port_file = tmp.0.join("daemon.port");
        let launch = BackendLaunch {
            paths: &paths,
            picker_port: 12345,
            application_name: "WGS Extract GUI",
            application_version: "2.0.0",
            api_token: "token-0123456789abcdef0123456789abcdef",
            ui_override: None,
            daemon_path: Some(&daemon_bin),
            app_settings_file: None,
            workspace_dir: None,
        };

        let command = build_backend_command(&launch, &port_file).unwrap();
        let args = command_args(&command);
        for flag in [
            "--next-dir",
            "--classic-web-dir",
            "--classic-dist-dir",
            "--resources-dir",
            "--ui",
        ] {
            assert!(!args.iter().any(|arg| arg == flag), "unexpected {flag}");
        }
    }

    #[test]
    fn resolve_bundled_daemon_path_prefers_daemon_dir_then_root_then_sidecar() {
        let tmp = TempDirGuard::new("daemon-resolve");
        let repo_root = tmp.0.join("resources");
        let exe_dir = tmp.0.join("bin");
        fs::create_dir_all(repo_root.join("daemon")).unwrap();
        fs::create_dir_all(&exe_dir).unwrap();
        let fake_exe = exe_dir.join("wgsextract-gui");

        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            None
        );

        let sidecar = exe_dir.join(DAEMON_BINARY_NAME);
        fs::write(&sidecar, b"sidecar").unwrap();
        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            Some(fs::canonicalize(&sidecar).unwrap())
        );

        let root_bin = repo_root.join(DAEMON_BINARY_NAME);
        fs::write(&root_bin, b"root").unwrap();
        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            Some(fs::canonicalize(&root_bin).unwrap())
        );

        let bundled = repo_root.join("daemon").join(DAEMON_BINARY_NAME);
        fs::write(&bundled, b"bundled").unwrap();
        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            Some(fs::canonicalize(&bundled).unwrap())
        );
    }

    #[test]
    fn explicit_relative_daemon_path_resolves_against_launch_cwd_not_repo_root() {
        let tmp = TempDirGuard::new("daemon-relpath");
        let launch_cwd = tmp.0.join("launcher-cwd");
        let repo_root = tmp.0.join("resource-root");
        fs::create_dir_all(&launch_cwd).unwrap();
        fs::create_dir_all(&repo_root).unwrap();

        let cwd_bin = launch_cwd.join(DAEMON_BINARY_NAME);
        let repo_bin = repo_root.join(DAEMON_BINARY_NAME);
        fs::write(&cwd_bin, b"launcher-binary").unwrap();
        fs::write(&repo_bin, b"different-repo-binary").unwrap();

        let expected = fs::canonicalize(&cwd_bin).unwrap();
        // Both bare name and ./relative path resolve against launch_cwd, never repo_root or PATH.
        let resolved_bare =
            resolve_explicit_daemon_path(Path::new(DAEMON_BINARY_NAME), &launch_cwd).unwrap();
        let resolved_dot =
            resolve_explicit_daemon_path(&PathBuf::from(".").join(DAEMON_BINARY_NAME), &launch_cwd)
                .unwrap();
        assert_eq!(resolved_bare, expected);
        assert_eq!(resolved_dot, expected);
        assert!(resolved_bare.is_absolute());

        let paths = sample_paths(&repo_root);
        let port_file = tmp.0.join("daemon.port");
        let command = build_backend_command(
            &BackendLaunch {
                paths: &paths,
                picker_port: 12345,
                application_name: "WGS Extract GUI",
                application_version: "2.0.0",
                api_token: "token-0123456789abcdef0123456789abcdef",
                ui_override: None,
                daemon_path: Some(&resolved_bare),
                app_settings_file: None,
                workspace_dir: None,
            },
            &port_file,
        )
        .unwrap();
        assert_eq!(
            command.get_program().to_string_lossy(),
            child_process_path(&expected)
        );
        assert_ne!(
            command.get_program().to_string_lossy(),
            child_process_path(&fs::canonicalize(&repo_bin).unwrap())
        );

        // Defensively refuse any non-absolute daemon_path passed directly to build_backend_command.
        assert!(build_backend_command(
            &BackendLaunch {
                paths: &paths,
                picker_port: 12345,
                application_name: "WGS Extract GUI",
                application_version: "2.0.0",
                api_token: "token-0123456789abcdef0123456789abcdef",
                ui_override: None,
                daemon_path: Some(Path::new(DAEMON_BINARY_NAME)),
                app_settings_file: None,
                workspace_dir: None,
            },
            &port_file,
        )
        .is_err());
    }

    #[test]
    fn resolve_users_workspace_dir_matches_node_defaults_dev_and_moved_settings() {
        let tmp = TempDirGuard::new("daemon-workspace");
        let home = tmp.0.join("home");
        let bundle_root = tmp.0.join("bundle");
        let settings_file = tmp.0.join("app-support").join("settings.json");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&bundle_root).unwrap();
        fs::create_dir_all(settings_file.parent().unwrap()).unwrap();

        // JSONC comments matching gui/examples/WGSExtract/manifest.json.
        fs::write(
            bundle_root.join("manifest.json"),
            r#"{
              "id": "wgs-extract",
              // Comment about user workspace location
              "defaultUsersWorkspace": "~/wgs-extract"
            }"#,
        )
        .unwrap();

        // Installed app default: ~/wgs-extract.
        assert_eq!(
            resolve_users_workspace_dir(
                &bundle_root,
                &settings_file,
                "WGSExtract-gui",
                Some(&home)
            ),
            home.join("wgs-extract")
        );

        // Development app default: ~/wgs-extract-dev.
        assert_eq!(
            resolve_users_workspace_dir(
                &bundle_root,
                &settings_file,
                "WGSExtract-gui-dev",
                Some(&home)
            ),
            home.join("wgs-extract-dev")
        );

        // Persisted moved workspace + network consent in settings.json overrides default.
        let moved = tmp.0.join("external-disk").join("my-wgs-workspace");
        fs::write(
            &settings_file,
            serde_json::json!({
                "networkConsent": "accepted",
                "networkMode": "low",
                "usersWorkspaces": {
                    "wgs-extract": moved.to_string_lossy()
                }
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(
            resolve_users_workspace_dir(
                &bundle_root,
                &settings_file,
                "WGSExtract-gui",
                Some(&home)
            ),
            moved
        );
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::{io::BufRead, sync::mpsc};

    #[test]
    fn final_exit_allows_the_backend_to_run_its_signal_handler() {
        let mut command = Command::new("/bin/sh");
        command
            .args([
                "-c",
                "trap 'printf \"stopped\\n\"; exit 0' TERM; printf 'ready\\n'; read line",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        let mut process = BackendChild::spawn(command).unwrap();
        let mut output = std::io::BufReader::new(process.child.stdout.take().unwrap());
        let mut ready = String::new();
        output.read_line(&mut ready).unwrap();
        assert_eq!(ready.trim(), "ready");
        let backend = BackendProcess(Arc::new(Mutex::new(Some(BackendState {
            process,
            port: 0,
            api_token: String::new(),
        }))));
        let (send, receive) = mpsc::channel();
        let reader = thread::spawn(move || {
            let mut line = String::new();
            output.read_line(&mut line).unwrap();
            let _ = send.send(line);
        });
        backend.signal_group_on_exit();
        assert_eq!(
            receive.recv_timeout(Duration::from_secs(3)).unwrap().trim(),
            "stopped"
        );
        reader.join().unwrap();
    }

    #[test]
    fn backend_cleanup_terminates_descendants_after_the_leader_exits() {
        let mut command = Command::new("/bin/sh");
        command
            .args(["-c", "sleep 10 & printf 'ready\\n'"])
            .stdout(Stdio::piped());
        let mut backend = BackendChild::spawn(command).unwrap();
        let mut output = std::io::BufReader::new(backend.child.stdout.take().unwrap());
        let mut ready = String::new();
        output.read_line(&mut ready).unwrap();
        assert_eq!(ready.trim(), "ready");
        let deadline = Instant::now() + Duration::from_secs(3);
        while !backend.has_exited().unwrap() {
            assert!(Instant::now() < deadline, "backend leader did not exit");
            thread::sleep(Duration::from_millis(10));
        }
        let (send, receive) = mpsc::channel();
        let reader = thread::spawn(move || send.send(output.read(&mut [0; 1])));
        drop(backend);
        assert_eq!(
            receive
                .recv_timeout(Duration::from_secs(3))
                .unwrap()
                .unwrap(),
            0
        );
        reader.join().unwrap().unwrap();
    }
}

#[cfg(windows)]
mod job {
    use std::{io, mem, os::windows::io::AsRawHandle, process::Child, ptr};

    use windows_sys::Win32::{
        Foundation::{CloseHandle, HANDLE},
        System::JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
            SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        },
    };

    pub(crate) struct KillOnCloseJob(HANDLE);

    // The handle is only used through thread-safe Win32 calls.
    unsafe impl Send for KillOnCloseJob {}

    impl KillOnCloseJob {
        pub(crate) fn containing(child: &Child) -> io::Result<Self> {
            // SAFETY: plain Win32 calls on handles we own; `info` outlives the call that reads it.
            unsafe {
                let handle = CreateJobObjectW(ptr::null(), ptr::null());
                if handle.is_null() {
                    return Err(io::Error::last_os_error());
                }
                let job = Self(handle);
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                if SetInformationJobObject(
                    handle,
                    JobObjectExtendedLimitInformation,
                    &info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION as *const _,
                    mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                ) == 0
                {
                    return Err(io::Error::last_os_error());
                }
                if AssignProcessToJobObject(handle, child.as_raw_handle() as HANDLE) == 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(job)
            }
        }
    }

    impl Drop for KillOnCloseJob {
        fn drop(&mut self) {
            // SAFETY: closing our own handle; with KILL_ON_JOB_CLOSE this ends every process in the job.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

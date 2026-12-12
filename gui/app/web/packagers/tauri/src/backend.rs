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
}

const DAEMON_BINARY_NAME: &str = if cfg!(windows) {
    "wgsextractd.exe"
} else {
    "wgsextractd"
};

/// Searches bundled resource and sidecar locations for an optional `wgsextractd` binary.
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
    candidates.into_iter().find(|path| path.is_file())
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
) -> Command {
    let mut command = Command::new(child_process_path(daemon_path));
    command
        .current_dir(child_process_path(&launch.paths.repo_root))
        .args(["--port", "0", "--host", "127.0.0.1", "--bundle"])
        .arg(child_process_path(&launch.paths.bundle_root))
        .arg("--picker-port")
        .arg(launch.picker_port.to_string())
        .arg("--manage-job-server");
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
    command
}

fn build_backend_command(
    launch: &BackendLaunch<'_>,
    port_file: &Path,
) -> Result<Command, Box<dyn std::error::Error>> {
    match launch.daemon_path {
        Some(daemon_path) => Ok(build_daemon_command(daemon_path, launch, port_file)),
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
        let token = "daemon-secret-token-0123456789abcdef";
        let launch = BackendLaunch {
            paths: &paths,
            picker_port: 49999,
            application_name: "WGS Extract GUI",
            application_version: "2.0.0",
            api_token: token,
            ui_override: Some("classic"),
            daemon_path: Some(&daemon_bin),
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
            Some(sidecar)
        );

        let root_bin = repo_root.join(DAEMON_BINARY_NAME);
        fs::write(&root_bin, b"root").unwrap();
        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            Some(root_bin)
        );

        let bundled = repo_root.join("daemon").join(DAEMON_BINARY_NAME);
        fs::write(&bundled, b"bundled").unwrap();
        assert_eq!(
            resolve_bundled_daemon_path(&repo_root, Some(&fake_exe)),
            Some(bundled)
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

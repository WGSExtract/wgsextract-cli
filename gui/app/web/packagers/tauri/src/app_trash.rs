//! macOS: Uninstall moves the running app to the Trash before removing what setup installed.
// Built on other Unix platforms only for its tests.
#![cfg_attr(not(target_os = "macos"), allow(dead_code))]

#[cfg(target_os = "macos")]
use std::fs;
use std::{
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

/// WebKit and AppKit keep these per-app folders under ~/Library, outside the app's data folder.
const LIBRARY_DATA_FOLDERS: &[&str] = &["WebKit", "HTTPStorages", "Saved Application State"];

/// The per-app folders WebKit and AppKit keep under ~/Library. None for an identifier that is
/// empty or not a single path component, which would name the shared folders themselves.
pub(crate) fn library_data_dirs(identifier: &str) -> Vec<PathBuf> {
    let usable = !identifier.is_empty()
        && identifier != "."
        && identifier != ".."
        && !identifier.contains(['/', '\\']);
    let Some(library) = home_dir()
        .filter(|_| usable)
        .map(|home| home.join("Library"))
    else {
        return Vec::new();
    };
    LIBRARY_DATA_FOLDERS
        .iter()
        .map(|folder| {
            let name = if *folder == "Saved Application State" {
                format!("{identifier}.savedState")
            } else {
                identifier.to_string()
            };
            library.join(folder).join(name)
        })
        .collect()
}

/// Removes `dirs` once this process has exited, from a detached shell that outlives it.
pub(crate) fn remove_after_exit(dirs: &[PathBuf]) -> Result<(), String> {
    if dirs.is_empty() {
        return Ok(());
    }
    Command::new("/bin/sh")
        .args([
            "-c",
            r#"pid=$1; shift; while kill -0 "$pid" 2>/dev/null; do sleep 0.1; done; rm -rf -- "$@""#,
            "wgsextract-gui-uninstall",
        ])
        .arg(std::process::id().to_string())
        .args(dirs)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(drop)
        .map_err(|error| format!("could not schedule the final cleanup: {error}"))
}

/// Moves the running `.app` into ~/.Trash and returns where it went. Fails when the app is not on
/// the home folder's volume (a mounted DMG, a translocated or external copy): the user drags it.
#[cfg(target_os = "macos")]
pub(crate) fn move_running_app_to_trash() -> Result<TrashedApp, String> {
    let executable = std::env::current_exe()
        .map_err(|error| format!("could not find the running app: {error}"))?;
    let app = app_bundle(&executable)
        .ok_or_else(|| format!("{} is not inside an app bundle", executable.display()))?;
    let trash = home_dir()
        .map(|home| home.join(".Trash"))
        .ok_or("could not find the home folder")?;
    fs::create_dir_all(&trash)
        .map_err(|error| format!("could not open {}: {error}", trash.display()))?;
    let destination = move_app_to_trash(&app, &trash).map_err(|error| {
        format!(
            "could not move {} to the Trash ({error}); drag it to the Trash instead",
            app.display()
        )
    })?;
    eprintln!("[uninstall] Moved the app to {}", destination.display());
    Ok(TrashedApp {
        original: app,
        destination,
    })
}

pub(crate) struct TrashedApp {
    original: PathBuf,
    destination: PathBuf,
}

impl TrashedApp {
    #[cfg(target_os = "macos")]
    pub(crate) fn restore_for_retry(&self) -> Result<(), String> {
        rename_exclusive(&self.destination, &self.original).map_err(|error| {
            format!(
                "Could not restore {} from the Trash: {error}",
                self.destination.display()
            )
        })
    }

    pub(crate) fn relocate(&self, path: &Path) -> PathBuf {
        match path.strip_prefix(&self.original) {
            Ok(relative) => self.destination.join(relative),
            Err(_) => path.to_path_buf(),
        }
    }
}

/// `.../Name.app/Contents/MacOS/binary` -> `.../Name.app`.
fn app_bundle(executable: &Path) -> Option<PathBuf> {
    let app = executable.parent()?.parent()?.parent()?;
    (app.extension()? == "app").then(|| app.to_path_buf())
}

#[cfg(target_os = "macos")]
fn rename_exclusive(source: &Path, destination: &Path) -> std::io::Result<()> {
    use std::{ffi::CString, io, os::unix::ffi::OsStrExt};

    let from = CString::new(source.as_os_str().as_bytes())?;
    let to = CString::new(destination.as_os_str().as_bytes())?;
    // SAFETY: both paths are NUL-terminated and live through the call.
    if unsafe { libc::renamex_np(from.as_ptr(), to.as_ptr(), libc::RENAME_EXCL) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[cfg(target_os = "macos")]
fn move_app_to_trash(app: &Path, trash: &Path) -> std::io::Result<PathBuf> {
    let stem = app
        .file_stem()
        .map(|stem| stem.to_string_lossy().into_owned())
        .unwrap_or_default();
    for copy in 1.. {
        let candidate = trash.join(if copy == 1 {
            format!("{stem}.app")
        } else {
            format!("{stem} {copy}.app")
        });
        match rename_exclusive(app, &candidate) {
            Ok(()) => return Ok(candidate),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }
    unreachable!()
}

fn home_dir() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .filter(|home| !home.is_empty())
        .map(PathBuf::from)
}

#[cfg(test)]
mod tests {
    use super::{app_bundle, library_data_dirs, remove_after_exit, TrashedApp};
    use std::path::Path;

    #[test]
    fn finds_the_app_bundle_of_the_executable() {
        assert_eq!(
            app_bundle(Path::new(
                "/Applications/WGSExtract.app/Contents/MacOS/wgsextract"
            )),
            Some(Path::new("/Applications/WGSExtract.app").to_path_buf())
        );
        assert_eq!(app_bundle(Path::new("/usr/local/bin/tool/x/y")), None);
    }

    #[test]
    fn lists_webkit_and_saved_state_folders() {
        let dirs = library_data_dirs("dev.example.app");
        assert!(dirs
            .iter()
            .any(|dir| dir.ends_with("Library/WebKit/dev.example.app")));
        assert!(dirs
            .iter()
            .any(|dir| dir.ends_with("Saved Application State/dev.example.app.savedState")));
    }

    #[test]
    fn rejects_identifiers_that_name_shared_folders() {
        for identifier in ["", ".", "..", "a/b", "a\\b"] {
            assert!(library_data_dirs(identifier).is_empty(), "{identifier:?}");
        }
    }

    #[test]
    fn schedules_removal_for_after_exit() {
        let dir = std::env::temp_dir().join(format!("gfc-after-exit-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        remove_after_exit(std::slice::from_ref(&dir)).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(300));
        assert!(dir.exists(), "removed while this process is still running");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn uninstall_can_run_bundled_tools_after_trashing_without_rewriting_external_paths() {
        let app = TrashedApp {
            original: "/Applications/Tool.app".into(),
            destination: "/Users/example/.Trash/Tool 2.app".into(),
        };
        assert_eq!(
            app.relocate(Path::new("/Applications/Tool.app/Contents/Resources/node")),
            Path::new("/Users/example/.Trash/Tool 2.app/Contents/Resources/node"),
        );
        let external = Path::new("/Applications/Tool.app-copy/node");
        assert_eq!(app.relocate(external), external);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn trashing_app_does_not_replace_an_existing_copy() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../out");
        std::fs::create_dir_all(&root).unwrap();
        let base = tempfile::tempdir_in(root).unwrap();
        let app = base.path().join("Tool.app");
        let trash = base.path().join("Trash");
        std::fs::create_dir(&app).unwrap();
        std::fs::create_dir_all(trash.join("Tool.app")).unwrap();
        let moved = super::move_app_to_trash(&app, &trash).unwrap();
        assert_eq!(moved, trash.join("Tool 2.app"));
        assert!(moved.is_dir());
        assert!(trash.join("Tool.app").is_dir());
        assert!(!app.exists());
        let trashed = TrashedApp {
            original: app.clone(),
            destination: moved,
        };
        std::fs::create_dir(&app).unwrap();
        assert!(trashed.restore_for_retry().is_err());
        std::fs::remove_dir(&app).unwrap();
        trashed.restore_for_retry().unwrap();
        assert!(app.is_dir());
    }
}

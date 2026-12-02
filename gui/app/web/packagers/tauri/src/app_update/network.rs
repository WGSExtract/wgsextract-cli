use std::{
    env, fs,
    path::{Component, Path, PathBuf},
};

use serde_json::Value;
use tauri::{AppHandle, Manager, Runtime};

use crate::AppPaths;

pub(crate) struct UpdateNetworkSettingsFile(pub(crate) PathBuf);

impl UpdateNetworkSettingsFile {
    pub(crate) fn resolve<R: Runtime>(app: &AppHandle<R>, paths: &AppPaths) -> tauri::Result<Self> {
        // Match applicationSupportDirectory and safePathComponent in the Node backend.
        let support = if cfg!(target_os = "macos") {
            app.path().home_dir()?.join("Library/Application Support")
        } else if cfg!(windows) {
            match nonempty_env_path("LOCALAPPDATA") {
                Some(path) => path,
                None => nonempty_env_path("USERPROFILE")
                    .map_or_else(|| app.path().home_dir(), Ok)?
                    .join("AppData/Local"),
            }
        } else {
            match nonempty_env_path("XDG_DATA_HOME") {
                Some(path) => path,
                None => app.path().home_dir()?.join(".local/share"),
            }
        };
        let name: String = paths
            .app_data_name
            .encode_utf16()
            .map(|unit| {
                char::from_u32(u32::from(unit))
                    .filter(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-'))
                    .unwrap_or('-')
            })
            .collect();
        let name = name.trim_matches(['.', '-']);
        let path = support
            .join(if name.is_empty() { "bundle" } else { name })
            .join("settings.json");
        Ok(Self(paths.repo_root.join(normalize_path(&path))))
    }
}

fn nonempty_env_path(name: &str) -> Option<PathBuf> {
    env::var_os(name)
        .filter(|path| !path.is_empty())
        .map(PathBuf::from)
}

// Node's path.join folds ".." without touching the filesystem.
fn normalize_path(path: &Path) -> PathBuf {
    let mut normalized = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir if normalized.file_name().is_some() => {
                normalized.pop();
            }
            Component::ParentDir if normalized.has_root() => {}
            other => normalized.push(other),
        }
    }
    normalized
}

pub(super) fn require_update_network<R: Runtime>(app: &AppHandle<R>) -> Result<(), &'static str> {
    let allowed = app
        .try_state::<UpdateNetworkSettingsFile>()
        .and_then(|path| fs::read(&path.0).ok())
        .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .is_some_and(|settings| {
            // Match networkAllowed(settings, "external"). Startup preferences and
            // automatic network cost are additional restrictions in the web layer.
            matches!(
                settings.get("networkConsent").and_then(Value::as_str),
                Some("accepted" | "deferred")
            ) && settings.get("networkMode").and_then(Value::as_str) != Some("off")
        });
    if allowed {
        Ok(())
    } else {
        super::write_update_status("network-not-allowed");
        Err("Network settings do not allow this update request.")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn issue_1905_settings_path_matches_node_through_absent_parent() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("settings.json");
        fs::write(&path, "{}").unwrap();
        let spelling = directory.path().join("missing/../settings.json");
        assert_eq!(fs::read_to_string(normalize_path(&spelling)).unwrap(), "{}");
    }
}

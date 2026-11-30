use std::{
    fs::{self, File},
    io,
    io::{Read, Seek, Write},
    path::Path,
    sync::Mutex,
};

use sha2::{Digest, Sha256};
use tempfile::TempDir;

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

pub(super) struct DownloadedUpdate {
    file: Mutex<File>,
    _directory: TempDir,
    digest: [u8; 32],
    length: u64,
}

impl tauri::Resource for DownloadedUpdate {}

impl DownloadedUpdate {
    pub(super) fn write(cache: &Path, bytes: &[u8]) -> io::Result<Self> {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
        builder.create(cache)?;
        let mut builder = tempfile::Builder::new();
        #[cfg(unix)]
        builder.permissions(fs::Permissions::from_mode(0o700));
        let directory = builder.prefix("update-").tempdir_in(cache)?;
        // The installer can exit this process on Windows without running Rust destructors.
        // An anonymous tempfile's contents are still cleaned up by the OS.
        let mut file = tempfile::tempfile_in(directory.path())?;
        #[cfg(unix)]
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
        file.write_all(bytes)?;
        Ok(Self {
            file: Mutex::new(file),
            _directory: directory,
            digest: Sha256::digest(bytes).into(),
            length: bytes.len() as u64,
        })
    }

    pub(super) fn read_verified(&self) -> io::Result<Vec<u8>> {
        // Use the original open file, not a path that can resolve to a replacement.
        let mut file = self
            .file
            .lock()
            .map_err(|_| io::Error::other("cached update file lock was poisoned"))?;
        file.rewind()?;
        let mut bytes = Vec::new();
        (&mut *file).take(self.length + 1).read_to_end(&mut bytes)?;
        if bytes.len() as u64 != self.length || Sha256::digest(&bytes)[..] != self.digest {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "cached update no longer matches the verified download",
            ));
        }
        Ok(bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn update_cache_rejects_modified_download_and_cleans_up() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../../out");
        fs::create_dir_all(&root).unwrap();
        let cache = tempfile::tempdir_in(root).unwrap();
        let downloaded = DownloadedUpdate::write(cache.path(), b"trusted").unwrap();
        let directory = downloaded._directory.path().to_owned();
        #[cfg(unix)]
        {
            assert_eq!(
                directory.metadata().unwrap().permissions().mode() & 0o777,
                0o700
            );
            assert_eq!(
                downloaded
                    .file
                    .lock()
                    .unwrap()
                    .metadata()
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o777,
                0o600
            );
        }
        assert_eq!(downloaded.read_verified().unwrap(), b"trusted");
        {
            let mut cached = downloaded.file.lock().unwrap();
            cached.rewind().unwrap();
            cached.write_all(b"changed").unwrap();
        }
        assert_eq!(
            downloaded.read_verified().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        drop(downloaded);
        assert!(!directory.exists());
    }
}

//! Whether this user can install an update over this copy of the app.
//!
//! On Windows the app may be installed for every user, in Program Files, which only administrators
//! may change. Its installer then needs an administrator: Windows asks an administrator's account to
//! confirm, but for a standard user the installer, started without elevation, would install a second,
//! per-user copy instead of updating this one. So that user is told to ask an administrator.

use std::path::Path;

use serde::Serialize;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) enum UpdateRights {
    /// The user can change the app's folder: the update installs as it always has.
    Allowed,
    /// Only an administrator can change it, and this user is one: Windows asks them to confirm.
    NeedsElevation,
    /// Only an administrator can change it, and this user isn't one: the update can't install.
    NeedsAdministrator,
}

impl UpdateRights {
    pub(crate) fn can_install(self) -> bool {
        self != Self::NeedsAdministrator
    }
}

/// The rights the running app's update needs, decided from its own folder.
pub(crate) fn update_rights() -> UpdateRights {
    let Some(folder) = std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf))
    else {
        return UpdateRights::Allowed;
    };
    rights_for(writable(&folder), can_elevate)
}

fn rights_for(writable: bool, can_elevate: impl FnOnce() -> bool) -> UpdateRights {
    if writable {
        UpdateRights::Allowed
    } else if can_elevate() {
        UpdateRights::NeedsElevation
    } else {
        UpdateRights::NeedsAdministrator
    }
}

/// Whether this process can create a file in `folder`, as the installer must.
fn writable(folder: &Path) -> bool {
    !cfg!(windows)
        || tempfile::Builder::new()
            .prefix(".update-rights-")
            .tempfile_in(folder)
            .is_ok()
}

#[cfg(not(windows))]
fn can_elevate() -> bool {
    true
}

/// Whether this user is an administrator: elevated now, able to elevate (an administrator's
/// filtered token under UAC), or, with UAC off, a member of Administrators.
#[cfg(windows)]
fn can_elevate() -> bool {
    use std::{mem, ptr};

    use windows_sys::Win32::{
        Foundation::{CloseHandle, HANDLE},
        Security::{
            CheckTokenMembership, CreateWellKnownSid, GetTokenInformation, TokenElevationType,
            TokenElevationTypeFull, TokenElevationTypeLimited, WinBuiltinAdministratorsSid,
            SECURITY_MAX_SID_SIZE, TOKEN_ELEVATION_TYPE, TOKEN_QUERY,
        },
        System::Threading::{GetCurrentProcess, OpenProcessToken},
    };

    // SAFETY: plain Win32 calls on a token handle we own and close, and buffers that outlive them.
    unsafe {
        let mut token: HANDLE = ptr::null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
            return false;
        }
        let mut elevation: TOKEN_ELEVATION_TYPE = 0;
        let mut length = 0u32;
        let read = GetTokenInformation(
            token,
            TokenElevationType,
            &mut elevation as *mut TOKEN_ELEVATION_TYPE as *mut _,
            mem::size_of::<TOKEN_ELEVATION_TYPE>() as u32,
            &mut length,
        );
        CloseHandle(token);
        if read != 0
            && (elevation == TokenElevationTypeFull || elevation == TokenElevationTypeLimited)
        {
            return true;
        }
        let mut sid = [0u8; SECURITY_MAX_SID_SIZE as usize];
        let mut size = SECURITY_MAX_SID_SIZE;
        if CreateWellKnownSid(
            WinBuiltinAdministratorsSid,
            ptr::null_mut(),
            sid.as_mut_ptr() as *mut _,
            &mut size,
        ) == 0
        {
            return false;
        }
        let mut member = 0;
        CheckTokenMembership(ptr::null_mut(), sid.as_mut_ptr() as *mut _, &mut member) != 0
            && member != 0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_folder_the_user_can_change_needs_no_administrator() {
        assert_eq!(rights_for(true, || panic!("not asked")), UpdateRights::Allowed);
    }

    #[test]
    fn an_administrators_folder_asks_an_administrator_or_tells_a_standard_user() {
        assert_eq!(rights_for(false, || true), UpdateRights::NeedsElevation);
        assert!(UpdateRights::NeedsElevation.can_install());
        assert_eq!(rights_for(false, || false), UpdateRights::NeedsAdministrator);
        assert!(!UpdateRights::NeedsAdministrator.can_install());
    }

    #[test]
    #[cfg(windows)]
    fn a_temporary_folder_is_writable() {
        let folder = tempfile::tempdir().unwrap();
        assert!(writable(folder.path()));
        assert!(std::fs::read_dir(folder.path()).unwrap().next().is_none());
    }
}

#[cfg(not(target_os = "macos"))]
use tauri::menu::AboutMetadata;
use tauri::menu::{
    IsMenuItem, Menu, MenuItem, PredefinedMenuItem, Submenu, HELP_SUBMENU_ID, WINDOW_SUBMENU_ID,
};
use tauri::Manager;

use crate::native_strings::NativeStrings;

pub(crate) const CHECK_FOR_UPDATES_MENU_ID: &str = "check-for-updates";
pub(crate) const LOAD_BUNDLE_MENU_ID: &str = "load-bundle";
pub(crate) const ABOUT_MENU_ID: &str = "about-wgsextract-gui";
#[cfg(target_os = "macos")]
pub(crate) const QUIT_MENU_ID: &str = "quit-wgsextract-gui";

const CLOSE_KEY: &str = if cfg!(windows) {
    "app.desktop.menu.closeWindows"
} else {
    "app.desktop.menu.close"
};
const MAXIMIZE_KEY: &str = if cfg!(target_os = "macos") {
    "app.desktop.menu.zoom"
} else {
    "app.desktop.menu.maximize"
};

pub(crate) fn app_menu<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    strings: &NativeStrings,
    allow_bundle_loader: bool,
) -> tauri::Result<Menu<R>> {
    let text = |key| strings.text(key);
    let name = app_name(app);
    let load_bundle = if allow_bundle_loader || cfg!(debug_assertions) {
        Some(MenuItem::with_id(
            app,
            LOAD_BUNDLE_MENU_ID,
            text("app.desktop.menu.loadBundle"),
            true,
            Some("CmdOrCtrl+O"),
        )?)
    } else {
        None
    };
    let check_for_updates = MenuItem::with_id(
        app,
        CHECK_FOR_UPDATES_MENU_ID,
        text("app.desktop.menu.checkUpdates"),
        true,
        None::<&str>,
    )?;
    let mut file_items: Vec<&dyn IsMenuItem<R>> = load_bundle
        .iter()
        .map(|item| item as &dyn IsMenuItem<R>)
        .collect();
    #[cfg(not(target_os = "macos"))]
    file_items.push(&check_for_updates);
    #[cfg(not(windows))]
    // Windows uses its NSIS uninstaller.
    let uninstall = MenuItem::with_id(
        app,
        crate::app_uninstall::UNINSTALL_MENU_ID,
        strings.format(
            "app.desktop.menu.uninstall",
            &[("name", &name.replace('&', "&&"))],
        ),
        true,
        None::<&str>,
    )?;
    #[cfg(not(windows))]
    file_items.push(&uninstall);
    let file_title = text("app.desktop.menu.file");
    #[cfg(any(target_os = "macos", windows))]
    let file = {
        let separator = PredefinedMenuItem::separator(app)?;
        let close = PredefinedMenuItem::close_window(app, Some(text(CLOSE_KEY)))?;
        #[cfg(windows)]
        let quit = PredefinedMenuItem::quit(app, Some(text("app.desktop.menu.exit")))?;
        if !file_items.is_empty() {
            file_items.push(&separator);
        }
        file_items.push(&close);
        #[cfg(windows)]
        file_items.push(&quit);
        Submenu::with_items(app, file_title, true, &file_items)?
    };
    #[cfg(not(any(target_os = "macos", windows)))]
    let file = Submenu::with_items(app, file_title, true, &file_items)?;
    main_menu(app, strings, &name, &file, &check_for_updates)
}

fn main_menu<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    strings: &NativeStrings,
    _name: &str,
    file: &Submenu<R>,
    _check_for_updates: &MenuItem<R>,
) -> tauri::Result<Menu<R>> {
    let text = |key| Some(strings.text(key));
    let edit = Submenu::with_items(
        app,
        strings.text("app.desktop.menu.edit"),
        true,
        &[
            &PredefinedMenuItem::undo(app, text("app.desktop.menu.undo"))?,
            &PredefinedMenuItem::redo(app, text("app.desktop.menu.redo"))?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, text("app.desktop.menu.cut"))?,
            &PredefinedMenuItem::copy(app, text("app.desktop.menu.copy"))?,
            &PredefinedMenuItem::paste(app, text("app.desktop.menu.paste"))?,
            &PredefinedMenuItem::select_all(app, text("app.desktop.menu.selectAll"))?,
        ],
    )?;
    let window = Submenu::with_id_and_items(
        app,
        WINDOW_SUBMENU_ID,
        strings.text("app.desktop.menu.window"),
        true,
        &[
            &PredefinedMenuItem::minimize(app, text("app.desktop.menu.minimize"))?,
            &PredefinedMenuItem::maximize(app, text(MAXIMIZE_KEY))?,
            #[cfg(target_os = "macos")]
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::close_window(app, text(CLOSE_KEY))?,
        ],
    )?;
    #[cfg(not(target_os = "macos"))]
    let about = PredefinedMenuItem::about(
        app,
        text("app.desktop.menu.aboutNative"),
        Some(AboutMetadata {
            name: Some(app.package_info().name.clone()),
            version: Some(app.package_info().version.to_string()),
            copyright: app.config().bundle.copyright.clone(),
            authors: app.config().bundle.publisher.clone().map(|name| vec![name]),
            ..Default::default()
        }),
    )?;
    let help = Submenu::with_id_and_items(
        app,
        HELP_SUBMENU_ID,
        strings.text("app.desktop.menu.help"),
        true,
        &[
            #[cfg(not(target_os = "macos"))]
            &about,
        ],
    )?;
    #[cfg(target_os = "macos")]
    let application =
        mac_application_menu(app, strings, &_name.replace('&', "&&"), _check_for_updates)?;
    #[cfg(target_os = "macos")]
    let view = Submenu::with_items(
        app,
        strings.text("app.desktop.menu.view"),
        true,
        &[&PredefinedMenuItem::fullscreen(
            app,
            text("app.desktop.menu.fullscreen"),
        )?],
    )?;
    Menu::with_items(
        app,
        &[
            #[cfg(target_os = "macos")]
            &application,
            file,
            &edit,
            #[cfg(target_os = "macos")]
            &view,
            &window,
            &help,
        ],
    )
}

#[cfg(target_os = "macos")]
fn mac_application_menu<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
    strings: &NativeStrings,
    name: &str,
    check_for_updates: &MenuItem<R>,
) -> tauri::Result<Submenu<R>> {
    let named = |key| strings.format(key, &[("name", name)]);
    let about = MenuItem::with_id(
        app,
        ABOUT_MENU_ID,
        named("app.desktop.menu.about"),
        true,
        None::<&str>,
    )?;
    // The predefined Quit invokes AppKit's terminate: directly, bypassing ExitRequested.
    let quit = MenuItem::with_id(
        app,
        QUIT_MENU_ID,
        named("app.desktop.menu.quit"),
        true,
        Some("Cmd+Q"),
    )?;
    Submenu::with_items(
        app,
        name,
        true,
        &[
            &about,
            check_for_updates,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::services(app, Some(strings.text("app.desktop.menu.services")))?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, Some(&named("app.desktop.menu.hide")))?,
            &PredefinedMenuItem::hide_others(
                app,
                Some(strings.text("app.desktop.menu.hideOthers")),
            )?,
            &PredefinedMenuItem::separator(app)?,
            &quit,
        ],
    )
}

pub(crate) fn request_about<R: tauri::Runtime>(app: &tauri::AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        if let Err(error) =
            window.eval("window.dispatchEvent(new Event('wgsextract-gui-show-about'))")
        {
            eprintln!("Failed to dispatch about event: {error}");
        }
    }
}

pub(crate) fn request_load_bundle<R: tauri::Runtime>(app: &tauri::AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        if let Err(error) =
            window.eval("window.dispatchEvent(new Event('wgsextract-gui-load-bundle'))")
        {
            eprintln!("Failed to dispatch load bundle event: {error}");
        }
    }
}

pub(crate) fn request_check_for_updates<R: tauri::Runtime>(app: &tauri::AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        if let Err(error) =
            window.eval("window.dispatchEvent(new Event('wgsextract-gui-check-for-updates'))")
        {
            eprintln!("Failed to dispatch update check event: {error}");
        }
    } else if let Err(error) = crate::gfc_update_check_from_menu(app.clone()) {
        // The backend refused the saved data, so there is no page to ask.
        eprintln!("Could not check for updates: {error}");
    }
}

pub(crate) fn app_name<R: tauri::Runtime, M: Manager<R>>(app: &M) -> String {
    app.config()
        .product_name
        .clone()
        .unwrap_or_else(|| "WGS Extract GUI".to_string())
}

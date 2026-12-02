use std::{
    collections::BTreeMap,
    sync::{OnceLock, RwLock},
};

use tauri::Manager;
use tauri_plugin_dialog::MessageDialogButtons;

type Catalog = BTreeMap<String, String>;

const ENGLISH_TOML: &str = include_str!("../../../../../resources/BuiltinStrings/strings.en.toml");

fn english() -> &'static Catalog {
    static ENGLISH: OnceLock<Catalog> = OnceLock::new();
    ENGLISH.get_or_init(|| toml::from_str(ENGLISH_TOML).expect("invalid English built-in catalog"))
}

#[derive(Clone, Default, PartialEq, Eq)]
pub(crate) struct NativeStrings(Catalog);

#[derive(Default)]
pub(crate) struct NativeLocale(RwLock<(NativeStrings, bool)>);

impl NativeStrings {
    pub(crate) fn for_app<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Self {
        app.state::<NativeLocale>()
            .0
            .read()
            .expect("native locale lock poisoned")
            .0
            .clone()
    }

    pub(crate) fn text(&self, key: &str) -> &str {
        self.0
            .get(key)
            .or_else(|| english().get(key))
            .map(String::as_str)
            .unwrap_or_else(|| panic!("missing native catalog key {key}"))
    }

    pub(crate) fn format(&self, key: &str, values: &[(&str, &str)]) -> String {
        let mut tail = self.text(key);
        let mut result = String::new();
        while let Some((before, after)) = tail.split_once("%{") {
            let Some((name, rest)) = after.split_once('}') else {
                break;
            };
            result.push_str(before);
            if let Some((_, value)) = values.iter().find(|(parameter, _)| *parameter == name) {
                result.push_str(value);
            }
            tail = rest;
        }
        result.push_str(tail);
        result
    }

    pub(crate) fn confirmation_buttons(
        &self,
        ok: &str,
        cancel: &str,
    ) -> Option<MessageDialogButtons> {
        let (confirm, decline) = (self.text(ok), self.text(cancel));
        // The dialog plugin identifies custom buttons by label, not position.
        if confirm.trim() == decline.trim() {
            eprintln!("Cannot show a confirmation with identical labels: {ok}, {cancel}");
            return None;
        }
        Some(MessageDialogButtons::OkCancelCustom(
            confirm.into(),
            decline.into(),
        ))
    }
}

#[tauri::command]
pub(crate) fn gfc_set_native_strings<R: tauri::Runtime>(
    app: tauri::AppHandle<R>,
    mut strings: Catalog,
    allow_bundle_loader: bool,
) -> Result<(), String> {
    // The local Web UI resolves the selected locale and built-in fallbacks.
    // Keep the embedded English catalog available before the page loads.
    strings.retain(|key, value| {
        (key.starts_with("app.desktop.") || key.starts_with("app.update."))
            && english().get(key).is_some_and(|base| base != value)
            && !value.is_empty()
            && !value.contains('\0')
    });
    let menu_state = (NativeStrings(strings), allow_bundle_loader);
    let locale = app.state::<NativeLocale>();
    if *locale.0.read().expect("native locale lock poisoned") == menu_state {
        return Ok(());
    }
    let menu = crate::menu::app_menu(&app, &menu_state.0, allow_bundle_loader)
        .map_err(|error| error.to_string())?;
    app.set_menu(menu).map_err(|error| error.to_string())?;
    *locale.0.write().expect("native locale lock poisoned") = menu_state;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktop_labels_use_the_web_catalog_and_fall_back_to_builtin_english() {
        let french: Catalog = toml::from_str(include_str!(
            "../../../../../resources/BuiltinStrings/strings.fr.toml"
        ))
        .unwrap();
        let load = "app.desktop.menu.loadBundle";
        let about = "app.desktop.menu.about";
        let strings = NativeStrings(BTreeMap::from([
            (load.into(), french[load].clone()),
            (about.into(), french[about].clone()),
        ]));
        let name = "Genome %{name}";
        assert_ne!(strings.text(load), NativeStrings::default().text(load));
        assert_eq!(strings.text(load), french[load]);
        assert_eq!(
            strings.format(about, &[("name", name)]),
            french[about].replace("%{name}", name)
        );
        assert_eq!(
            strings.text("app.update.install"),
            english()["app.update.install"]
        );
    }

    #[test]
    fn duplicate_dialog_labels_cannot_turn_cancel_into_consent() {
        let confirm = "app.desktop.uninstall.deleteFolder";
        let cancel = "app.desktop.uninstall.keepFolder";
        let strings = NativeStrings(Catalog::from([
            (confirm.into(), "Folder".into()),
            (cancel.into(), "Folder".into()),
        ]));
        assert!(strings.confirmation_buttons(confirm, cancel).is_none());
    }
}

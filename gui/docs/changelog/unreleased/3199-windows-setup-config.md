## Fixed

- Windows setup no longer makes `config.toml` read-only when adding missing
  settings. This bug first shipped in **0.17.2**. On desktop startup, a one-time
  repair checks the active workspace's declared config file and clears its
  read-only flag. **This may also clear a flag you set deliberately.** After a
  successful check is recorded for that path, later startups leave a read-only
  flag you set again alone. Links, hard-linked files and cloud placeholders are
  not repaired. If repair fails, the app still starts and saving reports a
  permissions error. To repair manually, clear **Read-only** in the file's
  **Properties**, or run `attrib -R "%USERPROFILE%\wgs-extract\config.toml"`
  in Command Prompt, adjusting the path if you moved your workspace.
- Replacing or removing an uploaded person photo on Windows now repairs that
  exact photo's read-only flag when needed. The photo bug also first shipped in
  **0.17.2**. Repeated uploads of the same image type remain editable; other
  files in the person's folder are left alone.

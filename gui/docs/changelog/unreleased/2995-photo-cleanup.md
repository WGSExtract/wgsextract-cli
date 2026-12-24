## Fixed

- Replacing a person photo now removes older uploaded photos on ReFS even when
  they share the same older Windows file index. Files whose identity cannot be
  verified stay in place and are reported in the app log. If the saved photo
  cannot be selected, the app explains this and refreshes the Library
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).

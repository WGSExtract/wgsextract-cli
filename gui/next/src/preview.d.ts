declare const __WGSE_LIBRARY_EDITS__: boolean;
declare const __WGSE_REAL_PREVIEW__: boolean;
declare const __WGSE_MOCK_GUIDED__: boolean;
declare const __WGSE_DEV_BUILD__: import("./dev-build-bar.ts").DevBuildInfo | null;
declare module "virtual:next-catalogues" {
  const catalogues: import("./locale.ts").Catalogues;
  export default catalogues;
}
declare module "virtual:next-catalogue/*" {
  const catalogue: Readonly<Record<string, string>>;
  export default catalogue;
}
declare module "virtual:next-dev-build-catalogues" {
  const catalogues: import("./dev-build-bar.ts").DevAnnotateSetupCatalogues;
  export default catalogues;
}

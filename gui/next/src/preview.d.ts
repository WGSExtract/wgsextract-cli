declare const __WGSE_LIBRARY_EDITS__: boolean;
declare const __WGSE_REAL_PREVIEW__: boolean;
declare const __WGSE_MOCK_GUIDED__: boolean;
declare module "virtual:next-catalogues" {
  const catalogues: import("./locale.ts").Catalogues;
  export default catalogues;
}

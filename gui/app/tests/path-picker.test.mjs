import assert from "node:assert/strict";
import test from "node:test";

const {
  bundlePickerDefaultPath,
  parentDirectory,
  rememberBundlePickerPath,
} = await import("../dist/web/src/client/bundle-picker-memory.js");
const { pathPickerDefaultPath } = await import("../dist/web/src/client/path-picker-defaults.js");

test("uses configured genome library as the default picker directory", () => {
  assert.equal(
    pathPickerDefaultPath(
      { id: "bam_path", kind: "path", defaultDirectory: "{{genome_library}}" },
      "",
      {
        fieldValues: { genome_library: "/genomes" },
        checkedOptions: {},
        configValues: {},
        bundleRootPath: "/bundle",
      },
    ),
    "/genomes",
  );
  assert.equal(
    pathPickerDefaultPath(
      { id: "bam_path", kind: "path", defaultDirectory: "{{genome_library}}" },
      "/samples/current.bam",
      {
        fieldValues: { genome_library: "/genomes" },
        checkedOptions: {},
        configValues: {},
        bundleRootPath: "/bundle",
      },
    ),
    "/samples/current.bam",
  );
});

test("bundle picker remembers its last directory separately from normal path defaults", () => {
  const storage = new MemoryStorage();
  storage.setItem("wgsextractGui.pathPicker.lastDirectory", "/ordinary/files");

  assert.equal(bundlePickerDefaultPath("/initial/bundle", storage), "/initial/bundle");
  rememberBundlePickerPath("/examples/GitHelper", storage);

  assert.equal(bundlePickerDefaultPath("/initial/bundle", storage), "/examples");
  rememberBundlePickerPath("C:\\Bundles\\GitHelper\\manifest.json", storage);
  assert.equal(bundlePickerDefaultPath("", storage), "C:\\Bundles");
  rememberBundlePickerPath("/downloads/GitHelper.zip", storage);
  assert.equal(bundlePickerDefaultPath("", storage), "/downloads");
  assert.equal(storage.getItem("wgsextractGui.pathPicker.lastDirectory"), "/ordinary/files");
  assert.equal(parentDirectory("C:\\Users\\fixture\\Bundles\\CurlWorkbench"), "C:\\Users\\fixture\\Bundles");
});

class MemoryStorage {
  constructor() {
    this.values = new Map();
  }

  getItem(key) {
    return this.values.has(key) ? this.values.get(key) : null;
  }

  setItem(key, value) {
    this.values.set(key, String(value));
  }
}

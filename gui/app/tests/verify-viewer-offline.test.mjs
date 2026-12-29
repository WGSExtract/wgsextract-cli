import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import test from "node:test";

const run = promisify(execFile);
for (const option of ["genes", "cytobands"]) {
  test(`#3159 offline ${option} verification forwards an existing resource`, async () => {
    const { stdout } = await run(process.execPath, ["--experimental-test-module-mocks", "--input-type=module", "-e", `
      import assert from 'node:assert/strict';
      import { mock } from 'node:test';
      import { mkdir, mkdtemp, writeFile, rm, access } from 'node:fs/promises';
      import { EventEmitter } from 'node:events';
      import path from 'node:path';
      const root = path.resolve('../..');
      await mkdir(path.join(root, 'out'), { recursive: true });
      const output = await mkdtemp(path.join(root, 'out/viewer-path-test-'));
      let invocation;
      try {
        mock.module('./scripts/prepare-viewer-fixtures.mjs', { namedExports: { prepareViewerFixtures: async () => {
          const reference = path.join(output, 'reference/genomes');
          const resources = path.join(output, 'reference/downloads');
          const library = path.join(output, 'mygenomes');
          for (const dir of [reference, resources, library]) await mkdir(dir, { recursive: true });
          const geneMap = path.join(resources, 'genes_hg38.tsv');
          await writeFile(geneMap, 'symbol\\tchrom\\tstart\\tend\\nDEMO\\tchr1\\t200\\t400\\n');
          return { reference, resources, geneMap, library, cram: 'reads.cram', large: 'large.bam', vcf: 'reads.vcf.gz' };
        } } });
        mock.module('./scripts/wgsextractd-bin.mjs', { namedExports: {
          ensureWgsextractd: () => 'daemon', defaultDesktopAssetArgs: () => [],
          startWgsextractd: async () => ({ url: 'http://127.0.0.1:1', close: async () => {} }),
        } });
        mock.module('./scripts/offline-cli-runtime.mjs', { namedExports: { offlineCliAppDir: async () => ({ appDir: output, dispose: async () => {} }) } });
        mock.module('node:child_process', { namedExports: { spawn: (_exe, args) => {
          invocation = args;
          const child = new EventEmitter();
          setImmediate(() => child.emit('close', 0));
          return child;
        } } });
        process.argv = [process.execPath, '--out', output, '--${option}'];
        await import('./scripts/verify-viewer-offline.mjs');
        const flag = '${option}' === 'genes' ? '--gene-map' : '--cytobands';
        const resource = invocation[invocation.indexOf(flag) + 1];
        await access(resource);
        assert.equal(path.dirname(resource), path.join(output, 'reference/downloads'));
        console.log('resource passed');
      } finally { await rm(output, { recursive: true, force: true }); }
    `], { cwd: new URL("..", import.meta.url), timeout: 30_000 });
    assert.match(stdout, /resource passed/);
  });
}

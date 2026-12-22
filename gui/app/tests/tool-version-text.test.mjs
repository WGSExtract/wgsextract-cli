import assert from "node:assert/strict";
import test from "node:test";

import { items } from "../../examples/WGSExtract/transforms/tools.mjs";

for (const version of ["Unknown", "Available", "cnvpytor 0.3.0"]) {
    test(`tool items omit unknown version markers: ${version}`, async () => {
        const result = await items({ details: { tools: [
            { name: "cnvpytor", group: "optional", status: "installed", version },
        ] } });
        assert.equal(result.items[0].values.details, version === "cnvpytor 0.3.0" ? version : "");
        assert.equal(result.items[0].status, "installed");
    });
}

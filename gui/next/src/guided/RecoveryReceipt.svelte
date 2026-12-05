<script lang="ts">
  import { visiblePath } from "./verification.ts";
  import { verificationText as copy } from "./verification-copy.ts";

  let { source, recovery, succeeded }: { source: string; recovery: string; succeeded: boolean } = $props();
</script>

<p role={succeeded ? "status" : "alert"}>{succeeded ? copy.moved : copy.failedWithRecovery}</p>
<dl>
  <dt>Original path</dt>
  <dd><code><bdi>{visiblePath(source)}</bdi></code></dd>
  <dt>Recovery path</dt>
  <dd><code><bdi>{visiblePath(recovery)}</bdi></code></dd>
</dl>
<p>{copy.restore}</p>

<style>
  dl {
    margin-block: 8px;
  }
  dt {
    font-weight: 650;
  }
  dd {
    margin: 0 0 6px;
  }
  code {
    white-space: break-spaces;
    overflow-wrap: anywhere;
  }
</style>

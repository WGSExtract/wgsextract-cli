<script lang="ts">
  import { settingsText as t } from "./strings.ts";

  let { enabled, change }: { enabled: boolean; change: (next: boolean) => void } = $props();
</script>

<label class="utility-field" for="use-names-in-links">
  <span>{t.useNamesInLinks}<small>{t.useNamesInLinksHelp}</small></span>
  <input
    class="ui-switch"
    id="use-names-in-links"
    type="checkbox"
    checked={enabled}
    onchange={(event) => change(event.currentTarget.checked)}
  />
</label>

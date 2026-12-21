<script lang="ts">
  import gpl from "../../../LICENSE?raw";
  import mit from "../../LICENSE?raw";
  import notices from "../../../NOTICE?raw";
  import { text } from "./strings.ts";
  const id = $props.id();
  const gplIdentifier = "GPL-3.0-or-later";
  let gplOpen = $state(false);
  let mitOpen = $state(false);
  let noticesOpen = $state(false);
</script>

<p>{text.aboutLicense}</p>
<p class="licence-links">
  <a href={`#${id}-gpl`} onclick={() => (gplOpen = true)}>{gplIdentifier}</a>
  <a href={`#${id}-mit`} onclick={() => (mitOpen = true)}>MIT</a>
  <a href={`#${id}-notices`} onclick={() => (noticesOpen = true)}>{text.aboutNotices}</a>
</p>
<details id={`${id}-gpl`} bind:open={gplOpen} hidden={!gplOpen}>
  <summary>{gplIdentifier}</summary>
  <pre>{gpl}</pre>
</details>
<details id={`${id}-mit`} bind:open={mitOpen} hidden={!mitOpen}>
  <summary>MIT</summary>
  <pre>{mit}</pre>
</details>
<details id={`${id}-notices`} bind:open={noticesOpen} hidden={!noticesOpen}>
  <summary>{text.aboutNotices}</summary>
  <pre>{notices}</pre>
</details>

<style>
  p {
    margin: 0;
  }
  .licence-links {
    display: flex;
    flex-wrap: wrap;
    gap: var(--sp-3);
  }
  pre {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    max-height: 20rem;
    overflow: auto;
    font-size: var(--fs-sm);
  }
</style>

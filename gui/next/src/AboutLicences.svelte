<script lang="ts">
  import gpl from "../../../LICENSE?raw";
  import mit from "../../LICENSE?raw";
  import notices from "../../../NOTICE?raw";
  import { tick } from "svelte";
  import { text } from "./strings.ts";
  const id = $props.id();
  const gplIdentifier = "GPL-3.0-or-later";
  let gplOpen = $state(false);
  let mitOpen = $state(false);
  let noticesOpen = $state(false);

  async function openLicence(event: MouseEvent, licence: "gpl" | "mit" | "notices") {
    event.preventDefault();
    if (licence === "gpl") gplOpen = true;
    if (licence === "mit") mitOpen = true;
    if (licence === "notices") noticesOpen = true;
    await tick();
    document.getElementById(`${id}-${licence}`)?.scrollIntoView({ block: "nearest" });
  }
</script>

<p>{text.aboutLicense}</p>
<p class="licence-links">
  <a href={`#${id}-gpl`} onclick={(event) => openLicence(event, "gpl")}>{gplIdentifier}</a>
  <a href={`#${id}-mit`} onclick={(event) => openLicence(event, "mit")}>MIT</a>
  <a href={`#${id}-notices`} onclick={(event) => openLicence(event, "notices")}>{text.aboutNotices}</a>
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

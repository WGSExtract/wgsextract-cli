<script lang="ts">
  import type { ComponentProps, Snippet } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { text } from "../strings.ts";
  import NavigationDrawer from "./NavigationDrawer.svelte";
  import TopBar from "./TopBar.svelte";

  let {
    bareSetup,
    focusMain,
    navigation,
    children,
    closeButton = $bindable(),
    parentLink = $bindable(),
    ...header
  }: Omit<ComponentProps<typeof TopBar>, "showMenu" | "menuOpen"> & {
    bareSetup: boolean;
    focusMain: () => void;
    navigation: Snippet<[compact: boolean]>;
    children: Snippet;
  } = $props();

  const compact = new MediaQuery("(max-width: 800px)");
  let menuOpen = $state(false);
  $effect(() => {
    if (!compact.current || bareSetup) menuOpen = false;
  });
</script>

<svelte:window onhashchange={() => (menuOpen = false)} />
<a
  class="skip"
  href="#main"
  onclick={(event) => {
    event.preventDefault();
    focusMain();
  }}
>
  {text.skip}
</a>
<div class="app" class:app-setup={bareSetup}>
  {#if !bareSetup}
    {#if compact.current}
      <NavigationDrawer bind:open={menuOpen}>{@render navigation(true)}</NavigationDrawer>
    {:else}
      {@render navigation(false)}
    {/if}
    <TopBar
      {...header}
      bind:closeButton
      bind:parentLink
      showMenu={compact.current ? () => (menuOpen = true) : undefined}
      {menuOpen}
    />
  {/if}
  {@render children()}
</div>

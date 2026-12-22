<script lang="ts">
  import type { ComponentProps, Snippet } from "svelte";
  import { onMount } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { onRouteChange } from "../router.ts";
  import { text } from "../strings.ts";
  import NavigationDrawer from "./NavigationDrawer.svelte";
  import TopBar from "./TopBar.svelte";

  let {
    bareSetup,
    menuOpen = $bindable(false),
    focusMain,
    navigation,
    children,
    closeButton = $bindable(),
    parentLink = $bindable(),
    ...header
  }: Omit<ComponentProps<typeof TopBar>, "showMenu" | "menuOpen"> & {
    bareSetup: boolean;
    menuOpen?: boolean;
    focusMain: () => void;
    navigation: Snippet<[compact: boolean]>;
    children: Snippet<[topBar: Snippet]>;
  } = $props();

  const compact = new MediaQuery("(max-width: 800px)");
  $effect(() => {
    if (!compact.current || bareSetup) menuOpen = false;
  });
  onMount(() =>
    onRouteChange(() => {
      menuOpen = false;
    })
  );
</script>

<a
  class="skip"
  href="#main-content"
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
  {/if}
  {#snippet topBar()}
    {#if !bareSetup}
      <TopBar
        {...header}
        bind:closeButton
        bind:parentLink
        showMenu={compact.current ? () => (menuOpen = true) : undefined}
        {menuOpen}
      />
    {/if}
  {/snippet}
  {@render children(topBar)}
</div>

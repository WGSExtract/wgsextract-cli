<script lang="ts">
  import { untrack } from "svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { initials, type Person } from "../library.ts";
  import { cachedPersonPhoto, loadPersonPhoto, photoCacheKey } from "../person-photo.ts";

  let {
    person,
    class: className = "",
    onDecodeError,
  }: {
    person: Pick<Person, "id" | "name" | "avatar">;
    class?: string;
    onDecodeError?: (failed: boolean) => void;
  } = $props();

  const location = desktopLocation();
  const avatarKey = $derived(person.avatar ? photoCacheKey(person.id, person.avatar) : "");
  let photoUrl = $state<string | null>(null);
  let decodedKey = $state("");
  let failedKey = $state("");

  $effect(() => {
    const avatar = person.avatar;
    const personId = person.id;
    const key = avatarKey;
    const remote = location.remote();

    if (!avatar) {
      photoUrl = null;
      untrack(() => onDecodeError?.(false));
      return;
    }

    const cached = cachedPersonPhoto(personId, avatar);
    if (cached) {
      photoUrl = cached;
      if (failedKey !== key) untrack(() => onDecodeError?.(false));
      return;
    }

    const controller = new AbortController();
    photoUrl = null;
    untrack(() => onDecodeError?.(false));
    void loadPersonPhoto(personId, avatar, remote, controller.signal)
      .then((url) => {
        if (controller.signal.aborted) return;
        photoUrl = url;
        if (!url) {
          failedKey = key;
          onDecodeError?.(true);
        }
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        photoUrl = null;
        failedKey = key;
        onDecodeError?.(true);
      });

    return () => controller.abort();
  });

  const showImage = $derived(Boolean(photoUrl) && failedKey !== avatarKey);
  const imageReady = $derived(showImage && decodedKey === avatarKey);

  function handleLoad() {
    decodedKey = avatarKey;
    if (failedKey === avatarKey) failedKey = "";
    onDecodeError?.(false);
  }

  function handleError() {
    failedKey = avatarKey;
    decodedKey = "";
    onDecodeError?.(true);
  }
</script>

<span class={className ? `avatar ${className}` : "avatar"} aria-hidden="true">
  {#if !imageReady}{initials(person.name)}{/if}
  {#if showImage && photoUrl}
    <img class="avatar-img" class:ready={imageReady} src={photoUrl} alt="" onload={handleLoad} onerror={handleError} />
  {/if}
</span>

<style>
  .avatar-img {
    position: absolute;
    inset: 0;
    inline-size: 100%;
    block-size: 100%;
    object-fit: cover;
    border-radius: inherit;
    opacity: 0;
  }
  .avatar-img.ready {
    opacity: 1;
  }
</style>

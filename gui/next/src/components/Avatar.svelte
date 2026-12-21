<script lang="ts">
  import { untrack } from "svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { initials, type Person } from "../library.ts";
  import {
    acquirePersonPhoto,
    DEFAULT_PHOTO_THUMB_SIZE,
    photoCacheKey,
    retainPersonPhoto,
    type PhotoLease,
    type PhotoThumbSize,
  } from "../person-photo.ts";

  let {
    person,
    size = DEFAULT_PHOTO_THUMB_SIZE,
    class: className = "",
    onDecodeError,
    onImageReady,
  }: {
    person: Pick<Person, "id" | "name" | "avatar">;
    size?: PhotoThumbSize;
    class?: string;
    onDecodeError?: (failed: boolean) => void;
    onImageReady?: (ready: boolean) => void;
  } = $props();

  let renderedSize = $state<DOMRectReadOnly>();
  const text = $derived.by(() => {
    const letters = initials(person.name);
    // Use the CSS circle, not the photo thumbnail size. Pairs need 26 px for wide glyphs
    // at the 9 px floor in wider system fonts; wide scripts also use one initial.
    return (renderedSize && renderedSize.width < 26) ||
      /[\p{Script=Han}\p{Script=Hangul}\p{Script=Hiragana}\p{Script=Katakana}]/u.test(letters)
      ? (Array.from(letters)[0] ?? "")
      : letters;
  });
  const location = desktopLocation();
  const avatarKey = $derived(person.avatar ? photoCacheKey(person.id, person.avatar, size) : "");
  let photoUrl = $state<string | null>(null);
  let decodedKey = $state("");
  let failedKey = $state("");

  $effect(() => {
    const avatar = person.avatar;
    const personId = person.id;
    const thumbSize = size;
    const key = avatarKey;
    const remote = location.remote();

    if (!avatar) {
      photoUrl = null;
      untrack(() => onDecodeError?.(false));
      return;
    }

    const cached = retainPersonPhoto(personId, avatar, thumbSize);
    if (cached) {
      photoUrl = cached.url;
      untrack(() => onDecodeError?.(failedKey === key));
      return () => cached.release();
    }

    let lease: PhotoLease | null = null;
    const controller = new AbortController();
    photoUrl = null;
    untrack(() => onDecodeError?.(false));
    void acquirePersonPhoto(personId, avatar, remote, controller.signal, thumbSize)
      .then((next) => {
        if (controller.signal.aborted) {
          next?.release();
          return;
        }
        lease = next;
        photoUrl = next?.url ?? null;
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        photoUrl = null;
      });

    return () => {
      controller.abort();
      lease?.release();
      lease = null;
    };
  });

  const showImage = $derived(Boolean(photoUrl) && failedKey !== avatarKey);
  const imageReady = $derived(showImage && decodedKey === avatarKey);

  $effect(() => {
    const ready = imageReady;
    untrack(() => onImageReady?.(ready));
  });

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

<span class={className ? `avatar ${className}` : "avatar"} aria-hidden="true" bind:contentRect={renderedSize}>
  {#if !imageReady}<span class="avatar-initials" data-glyphs={Array.from(text).length}>{text}</span>{/if}
  {#if showImage && photoUrl}
    <img class="avatar-img" class:ready={imageReady} src={photoUrl} alt="" onload={handleLoad} onerror={handleError} />
  {/if}
</span>

<style>
  .avatar {
    position: relative;
    overflow: hidden;
  }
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

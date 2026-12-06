<script lang="ts">
  import type { SVGAttributes } from "svelte/elements";
  import { wgseIconElements, type WgseIconName } from "./wgse-svg.ts";

  type Props = {
    name: WgseIconName;
    size?: number | string;
    strokeWidth?: number | string;
    class?: string;
    "aria-hidden"?: SVGAttributes<SVGSVGElement>["aria-hidden"];
  } & Omit<SVGAttributes<SVGSVGElement>, "width" | "height" | "stroke-width" | "class" | "aria-hidden">;

  let { name, size = 24, strokeWidth = 2, class: className, "aria-hidden": ariaHidden, ...rest }: Props = $props();

  const elements = $derived(wgseIconElements[name]);
  const hidden = $derived(
    ariaHidden ?? (rest["aria-label"] || rest["aria-labelledby"] || rest.role ? undefined : true)
  );
  const svgClass = $derived(className ? `wgse-icon wgse-icon-${name} ${className}` : `wgse-icon wgse-icon-${name}`);
</script>

<svg
  xmlns="http://www.w3.org/2000/svg"
  width={size}
  height={size}
  viewBox="0 0 24 24"
  fill="none"
  stroke="currentColor"
  stroke-width={strokeWidth}
  stroke-linecap="round"
  stroke-linejoin="round"
  class={svgClass}
  data-wgse-icon={name}
  aria-hidden={hidden}
  {...rest}
>
  {#each elements as element, index (`${name}-${index}`)}
    <svelte:element this={element.tag} {...element.attrs} />
  {/each}
</svg>

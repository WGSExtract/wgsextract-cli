<script lang="ts">
  import { formText } from "./form-text.ts";
</script>

<div class="notice unassigned">
  <div>
    <strong>{formText.theseReadsAreUnassigned}</strong><span>
      {formText.youCanAssignThemToA}
    </span>
  </div>
  <a class="ui-button" data-size="small" href="/next/">{formText.openLibrary}</a>
</div>

<style>
  .unassigned {
    justify-content: space-between;
    margin-top: 14px;
    max-width: none;
    color: var(--c-info);
    background: var(--c-info-soft);
    border-color: var(--c-border-strong);
  }
  .unassigned a {
    text-decoration: none;
  }
</style>

<script lang="ts"></script>

<span aria-hidden="true"></span>

<style>
  span {
    display: inline-block;
    flex: none;
    width: 13px;
    height: 13px;
    border: 2px solid var(--c-border-strong);
    border-top-color: var(--v2-cyan);
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
  }
  @keyframes spin {
    to {
      transform: rotate(1turn);
    }
  }
  @media (prefers-reduced-motion: reduce) {
    span {
      animation: none;
    }
  }
</style>

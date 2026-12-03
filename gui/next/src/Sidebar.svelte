<script lang="ts">
  import { BookOpen, Database, ListTodo, ScanLine, Settings, Smartphone, Wrench } from "@lucide/svelte";
  import { initials, type Person } from "./library.ts";
  import logo from "./logo.svg";
  import { text } from "./strings.ts";
  import { accessText, type DesktopAccessPage } from "./routes/access/text.ts";
  import { jobsText } from "./jobs/text.ts";

  let { people, selection, settings, references, tools, jobsRoute, activeJobs, learn, access }:
    { people: Person[]; selection: string | null; settings: boolean; references: boolean; tools: boolean;
      jobsRoute: boolean; activeJobs: number; learn: boolean; access: DesktopAccessPage | null } = $props();
</script>

<nav class="sidebar" aria-label={text.title}>
  <a class="brand" href="#library"><img src={logo} alt="" width="26" height="26">{text.title}</a>
  <a class="nav" href="#library" aria-current={!settings && !references && !tools && !jobsRoute && !learn && !access && !selection ? "page" : undefined}><Database size={17} aria-hidden="true" />{text.library}</a>
  {#if people.length}
    <div class="rail-label">{text.people}</div>
    {#each people as person (person.id)}
      <a class="nav person-nav" href={`#person/${encodeURIComponent(person.id)}`} aria-current={!settings && selection === person.id ? "page" : undefined}>
        <span class="avatar" aria-hidden="true">{initials(person.name)}</span><span>{person.name}</span>
      </a>
    {/each}
  {/if}
  <div class="rail-divider"></div>
  <a class="nav" href="#jobs" aria-current={jobsRoute ? "page" : undefined}>
    <ListTodo size={17} aria-hidden="true" />{text.jobs}
    {#if activeJobs > 0}<span class="job-count">{jobsText.countInRail(activeJobs)}</span>{/if}
  </a>
  <a class="nav" href="#tools" aria-current={tools ? "page" : undefined}><Wrench size={17} aria-hidden="true" />{text.allTools}</a>
  <a class="nav" href="#references" aria-current={references ? "page" : undefined}><Database size={17} aria-hidden="true" />{text.references}</a>
  <a class="nav" href="#learn" aria-current={learn ? "page" : undefined}><BookOpen size={17} aria-hidden="true" />{text.learn}</a>
  <a class="nav" href="#viewer" aria-current={access === "viewer" ? "page" : undefined}><ScanLine size={17} aria-hidden="true" />{accessText.viewer.title}</a>
  <a class="nav" href="#phone" aria-current={access === "phone" ? "page" : undefined}><Smartphone size={17} aria-hidden="true" />{accessText.phone.title}</a>
  <a class="nav settings-nav" href="#settings" aria-current={settings ? "page" : undefined}><Settings size={17} aria-hidden="true" />{text.settings}</a>
</nav>

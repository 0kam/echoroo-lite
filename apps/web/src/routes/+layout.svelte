<script lang="ts">
  import { resolve } from '$app/paths';
  import { onMount,tick,untrack } from 'svelte';
  import { beforeNavigate,afterNavigate } from '$app/navigation';
  import { page } from '$app/state';
  import { app, t, activeJob, datasetOf, siteOf, setLocale, rememberDataset, restorePreferences, startSession, type Job } from '$lib/app.svelte';
  import ModelChoice from '$lib/ModelChoice.svelte';
  import UpdateControl from '$lib/UpdateControl.svelte';
  import UpgradeQuestion from '$lib/UpgradeQuestion.svelte';
  import { fill } from '$lib/workflow';
  import { checkForUpdate, update } from '$lib/update.svelte';
  import ActivityBar from '$lib/ui/ActivityBar.svelte';
  import Toasts from '$lib/ui/Toasts.svelte';
  import './app.css';
  let { children } = $props();
  // Each page's scroll position and the page it was left for: it is restored only when coming straight back from that page,
  // so a return link after a longer detour (species page → species AI → check → species page) opens at the top.
  const scrollPositions=new Map<string,{top:number;to:string|undefined}>();
  const scrollKey=(url:URL|undefined=page.url)=>url?.hash.split('?')[0];
  let stopRestore=()=>{},restoring=false;
  // A page that changes only its query while its scroll is still being restored (the sound map reopening its last group) keeps that restore.
  const redirect=(from:{url:URL}|null,to:{url:URL}|null)=>restoring&&!!from&&scrollKey(from.url)===scrollKey(to?.url);
  // A page left by finishing its task (a programmatic goto elsewhere, e.g. after adding recordings) opens at the top next time.
  beforeNavigate(({from,to,type})=>{if(redirect(from,to))return;stopRestore();
    if(type==='goto'&&scrollKey(to?.url)!==scrollKey())scrollPositions.delete(scrollKey());else scrollPositions.set(scrollKey(),{top:document.querySelector('main')?.scrollTop??0,to:scrollKey(to?.url)});});
  afterNavigate(async({from,to})=>{
    if(redirect(from,to))return;
    await tick();const main=document.querySelector('main');if(!main)return;
    const saved=scrollPositions.get(scrollKey()),target=saved&&saved.to===scrollKey(from?.url)?saved.top:0;
    const restore=()=>{main.scrollTop=target;if(main.scrollHeight-main.clientHeight>=target)stopRestore();};
    // Results arrive after navigation; restore once the list has its full height.
    const observer=new MutationObserver(restore);
    const events=['wheel','touchstart','keydown','pointerdown'];
    restoring=true;
    stopRestore=()=>{restoring=false;observer.disconnect();events.forEach(event=>main.removeEventListener(event,stopRestore));};
    events.forEach(event=>main.addEventListener(event,stopRestore,{once:true}));
    observer.observe(main,{childList:true,subtree:true});restore();
  });
  const job = $derived(activeJob());
  const route = $derived(page.route.id ?? '');
  // Where a job's result is shown: the site's results, or its sound map.
  const resultOf = (item: Job) => item.stage.startsWith('explore_') ? resolve(`/datasets/${item.dataset_id}/explore`) : resolve(`/datasets/${item.dataset_id}`);
  const showing = (item: Job) => route === (item.stage.startsWith('explore_') ? '/datasets/[id]/explore' : '/datasets/[id]')
    && siteOf(datasetOf(Number(page.params.id)))?.id === siteOf(datasetOf(item.dataset_id))?.id;
  // A job that finishes while its result page is not open leaves a notice linking to it, until that page is opened.
  let finished = $state<Job | null>(null), watched: number | null = null;
  $effect(() => { const now = job; untrack(() => {
    if (watched !== null && now?.id !== watched) { const done = app.jobs.find(item => item.id === watched); if (done?.status === 'complete' && !showing(done)) finished = done; }
    watched = now?.id ?? null; if (now) finished = null; }); });
  $effect(() => { void route; void page.params.id; untrack(() => { if (finished && showing(finished)) finished = null; }); });
  const current = (prefix: string, exact = false) => exact ? route === prefix : route.startsWith(prefix);
  // Visiting a dataset route makes it the working dataset for subsequent navigation.
  $effect(() => {
    const id = Number(page.params.id);
    if (route.startsWith('/datasets/[id]') && Number.isInteger(id) && id !== app.datasetId) rememberDataset(id);
  });
  onMount(() => { restorePreferences(); void checkForUpdate(); return startSession(); });
</script>

<svelte:head><title>Echoroo Lite</title><link rel="icon" type="image/svg+xml" href="/favicon.svg" /></svelte:head>

<ActivityBar />
<div class="shell">
  <header class="topbar">
    <a class="brand" href={resolve('/')}><img src="/echoroo.png" alt="" /> Echoroo <b>Lite</b></a>
    {#if update.current}<span class="muted version">{fill('appVersion', { version: update.current })}</span>{/if}
    <nav class="main-nav" aria-label={t('workflow')}>
      <a href={resolve('/datasets')} class:current={current('/datasets')}>{t('navLibrary')}</a>
      <a href={resolve('/quiz')} class:current={current('/quiz')}>{t('quiz')}</a>
      <a href={resolve('/settings')} class:current={current('/settings')}>{t('navSettings')}</a>
    </nav>
    <span class="spacer"></span>
    <!-- One chip: a task started from a page wins over an analysis job, and links back to that page. -->
    <span aria-live="polite">{#if app.operation}
      <a class="jobchip" href={app.operation.href}><span class="dot-pulse"></span>{t(app.operation.label)}
        <!-- The count changes every 2 s: shown, but not read out again and again by this live region. -->
        {#if app.scan?.total}<span aria-hidden="true">{app.scan.done.toLocaleString(app.locale)} / {app.scan.total.toLocaleString(app.locale)}</span>{/if}</a>
    {:else if job}
      {@const target = datasetOf(job.dataset_id)}
      {@const explore = job.stage.startsWith('explore_')}
      <a class="jobchip" href={explore ? resolve(`/datasets/${job.dataset_id}/explore`) : resolve('/datasets')}><span class="dot-pulse"></span>{fill('jobLine', { status: t(explore ? 'eMaking' : 'analysisInProgress'), progress: siteOf(target)?.name ?? '' })}</a>
    {:else if finished}
      <a class="jobchip done" href={resultOf(finished)}>✓ {fill(finished.stage.startsWith('explore_') ? 'jobDoneMap' : 'jobDoneAnalysis', { site: siteOf(datasetOf(finished.dataset_id))?.name ?? '' })}</a>
    {/if}</span>
    <select aria-label={t('language')} value={app.locale} onchange={e => setLocale(e.currentTarget.value as 'ja' | 'en')}>
      <option value="ja">日本語</option><option value="en">English</option>
    </select>

  </header>
  <!-- Data made by a newer app: the page itself offers the update, without "Later". -->
  {#if !update.later && app.connectionError !== 'data_newer'}<UpdateControl strip />{/if}
  <main class="main">
    {#if app.connected}
      <!-- A lost connection is reported in the page, not in the top bar. -->
      {#if app.connectionError}<p class="error connection" role="alert">{t(app.connectionError)}</p>{/if}
      {#if app.ai.confirmed}
        {#key page.url.hash}{@render children()}{/key}
        <UpgradeQuestion />
      {:else}
        <!-- First run: the AI choice comes before everything else; saving it sets `confirmed`. -->
        <div class="page narrow">
          <div class="page-header"><div><h1>{t('firstRunTitle')}</h1><p>{t('firstRunIntro')}</p></div></div>
          <section class="panel"><ModelChoice firstRun /></section>
        </div>
      {/if}
    {:else}
      <div class="page"><div class="panel empty" role="status">
        <p class:error={!!app.connectionError}>{t(app.connectionError || 'connecting')}</p>
        {#if ['data_incompatible', 'data_newer', 'startup_failed'].includes(app.connectionError) && app.dataFolder}<p>{t('dataFolderPath')} <code>{app.dataFolder}</code></p>{/if}
        {#if app.connectionError === 'data_newer'}<UpdateControl page quiet />
        {:else if app.connectionError}<button class="button" onclick={() => location.reload()}>{t('retryConnection')}</button>{/if}
      </div></div>
    {/if}
  </main>
</div>
<Toasts />

<style>
  .connection { max-width: 1120px; margin: 0 auto 16px; }
  .version { white-space: nowrap; font-size: 13px; }
  .dot-pulse { width: 8px; height: 8px; border-radius: 50%; background: currentColor; animation: pulse 1.2s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .3; } }
</style>

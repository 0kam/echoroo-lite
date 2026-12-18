<script lang="ts">
  import { resolve } from '$app/paths';
  import { page } from '$app/state';
  import { untrack } from 'svelte';
  import { goto } from '$app/navigation';
  import { api,cached,fresh } from '$lib/api.svelte';
  import { app,t,activeJob,datasetOf,dayRange,duration,refreshCatalog,siteOf } from '$lib/app.svelte';
  import { commonName } from '$lib/species';
  import { activity,activityLine,analysisSeconds,checkName,fewBelow,fill,modelIntro,presenceText,rangeQuery,remainingSounds,roughTime,speciesGroup,workload,type Overview } from '$lib/workflow';
  import Button from '$lib/ui/Button.svelte';
  import Spinner from '$lib/ui/Spinner.svelte';
  import JobStatus from '$lib/JobStatus.svelte';
  import { createTask } from '$lib/ui/task.svelte';
  import { NO_JAPAN,familyName,rollupTitle,speciesName,type RollupSummary } from '$lib/rollups';
  const id=$derived(Number(page.params.id));
  const job=$derived(activeJob());
  const siteJobs=$derived(app.jobs.filter(j=>app.datasets.find(d=>d.id===j.dataset_id)?.site_id===app.datasets.find(d=>d.id===id)?.site_id));
  const jobSignature=$derived(siteJobs.map(j=>`${j.id}:${j.status}`).join(','));
  // Results are saved per recording, so the list can grow while a job runs.
  const progress=$derived(siteJobs.filter(j=>j.status==='running').map(j=>`${j.id}:${j.done}`).join(','));
  let result=$state<Overview|null>(null),first=$state(''),last=$state(''),loading=$state(true),error=$state('');
  let request=0,inFlight=false,started=0,took=0;
  const show=(data:Overview)=>{result=data;first=data.start_date;last=data.end_date;};
  // `quiet`: refresh behind the current result without the loading line. The result last seen here is shown at once and refreshed quietly.
  async function load(quiet=false) {
    const query=new URL(page.url.hash.slice(1)||page.url.pathname+page.url.search,page.url).searchParams,from=query.get('start_date')??'',to=query.get('end_date')??'';
    const path=`/datasets/${id}/overview${from&&to?`?${rangeQuery(from,to)}`:''}`,seen=result?null:cached<Overview>(path);
    if(seen){show(seen);quiet=true;}
    const version=++request;if(!quiet)loading=true;error='';inFlight=true;started=performance.now();
    try {const data=await fresh<Overview>(path);
      if(version===request)show(data);}
    catch(e){if(version===request)error=e instanceof Error?e.message:'unknown_error';}
    finally{if(version===request){loading=false;inFlight=false;took=performance.now()-started;}}
  }
  $effect(()=>{void id;void jobSignature;void page.url.hash;void page.url.search;untrack(()=>void load());});
  // Progress reloads are throttled so a large overview does not compete with analysis; a skipped one is retried on a later catalogue poll.
  $effect(()=>{if(progress&&untrack(()=>!inFlight&&performance.now()-started>=Math.max(10000,5*took)))untrack(()=>void load(true));});
  // Saved reports are counted in the background; without an answer the link is simply not shown.
  let saved=$state(0);
  $effect(()=>{const current=id;saved=0;api<unknown[]>(`/datasets/${current}/exports`).then(list=>{if(current===id)saved=list.length;},()=>{});});
  // Sounds the AI answered with a bird not usual at the site in that season, by family; loaded behind the species list.
  let rollups=$state<RollupSummary|null>(null);
  let heardTotal=$state(0);
  $effect(()=>{const current=id;heardTotal=0;api<{total:number}>(`/datasets/${current}/heard/records?limit=1`).then(value=>{if(current===id)heardTotal=value.total;},()=>{});});
  // Values, not `result` itself, which every refresh replaces.
  const scope=$derived(result?rangeQuery(result.start_date,result.end_date):''),revision=$derived(result?.analysed_recordings);
  $effect(()=>{const current=id,period=scope;void revision;if(!period)return;untrack(()=>rollups??=cached<RollupSummary>(`/datasets/${current}/rollups?${period}`)??null);
    // While roll-ups are still being found behind the page (a site analysed by an earlier version), the list is asked for again.
    let timer:ReturnType<typeof setTimeout>|undefined,gone=false;
    const load=()=>fresh<RollupSummary>(`/datasets/${current}/rollups?${period}`).then(value=>{if(gone||current!==id)return;rollups=value;if(value.pending)timer=setTimeout(load,5000);},()=>{});
    void load();return()=>{gone=true;clearTimeout(timer);};});
  const rollupTotal=$derived(rollups?.families.reduce((sum,row)=>sum+row.sounds,0)??0);
  const listSep=$derived(app.locale==='ja'?'・':', ');
  const analyze=createTask(async()=>{await api('/jobs',{dataset_id:id,recording_id:null});await refreshCatalog();},{toast:true});
  const range=$derived(result?`?${rangeQuery(result.start_date,result.end_date)}`:'');
  type Row=Overview['species'][number];
  const order=['confirmed','missed','check','few','rare'] as const;
  const groups=$derived(Object.fromEntries(order.map(key=>[key,result?.species.filter(row=>speciesGroup(row,result!.recorded_seconds)===key)??[]])) as Record<typeof order[number],Row[]>);
  // The next step: the most-detected species nobody has listened to yet; then the few detections (A5); species rare here only when nothing else is left.
  const stage=$derived(groups.check.length?'check':groups.few.length?'few':'rare');
  const next=$derived(groups[stage].find(row=>row.presence.status==='unchecked'));
  const speciesHref=(row:Row)=>`${resolve(`/datasets/${id}/species/${row.species.id}`)}${range}&engine=${row.models.find(m=>(m.candidate_windows??0)>0)?.engine??'auto'}`;
  const reports=$derived(`${resolve(`/datasets/${id}/reports`)}${range}`);
  const titles={confirmed:'wGroupConfirmed',missed:'wGroupMissed',check:'wGroupCheck',few:'wGroupFew',rare:'wGroupRare'};
  // A column that says the same thing on every row becomes one note above the table.
  const anyActivity=$derived(!!result?.species.some(row=>activity(row.models)!=='not_started'));
  // Listening still needed for "when and how much" on the species worth checking (A2, B3: one AI each).
  const left=$derived([...groups.confirmed,...groups.check].map(row=>remainingSounds(row.models)).filter(Boolean));
  const leftSounds=$derived(left.reduce((sum,sounds)=>sum+sounds,0)),effort=$derived(workload(leftSounds));
  const days=$derived(result?Math.round((Date.parse(result.end_date)-Date.parse(result.start_date))/86400000)+1:0);
  const unanalysed=$derived(result?result.records-result.analysed_recordings:0);
  // Recordings analysed by an earlier version that the user chose to analyse again, when nothing else is left to analyse.
  const redoLeft=$derived(result&&!unanalysed?Math.max(0,...result.pending_analysis.map(work=>work.recordings)):0);
  const estimate=$derived(result?analysisSeconds(result.pending_analysis):null);
  // Over 30 minutes, point to the faster Kinglet AIs unless one is already the main AI.
  const suggestFaster=$derived(estimate!=null&&estimate>1800&&!app.ai.main.startsWith('kinglet')&&app.ai.models.some(m=>m.id.startsWith('kinglet')&&m.available));
  // Which folded parts ("few", "rare", the out-of-Japan answers) were opened or closed, kept for going back to this page.
  const foldKey=`echoroo-groups-${page.params.id}`;
  const folds:Record<string,boolean>=(()=>{try{return JSON.parse(sessionStorage.getItem(foldKey)||'{}');}catch{return {};}})();
  // Only a state that differs from the default is kept, so the opening's own toggle event changes nothing.
  const fold=(key:string,open:boolean)=>{if(open===(stage===key))delete folds[key];else folds[key]=open;sessionStorage.setItem(foldKey,JSON.stringify(folds));};
  // The detection count that separates "Needs checking" from "Few detections" (speciesGroup), as a whole number of sounds.
  const fewLine=$derived(result?Math.ceil(fewBelow(result.recorded_seconds)):0);
  // The built-in AIs named in the table, each introduced once.
  const aiNames=$derived(new Intl.ListFormat(app.locale).format([...new Set(result?.species.flatMap(row=>row.models.map(model=>model.engine))??[])].filter(engine=>engine!=='custom').map(modelIntro)));
  const jobHere=$derived(job&&app.datasets.find(d=>d.id===job.dataset_id)?.site_id===result?.site.id?job:null);
</script>
{#snippet table(rows:Row[])}<div class="table-wrap"><table><colgroup><col class="name"/><col/><col class="state"/>{#if anyActivity}<col class="state"/>{/if}</colgroup>
  <thead><tr><th>{t('species')}</th><th>{t('wDetection')}</th><th>{t('wPresence')}</th>{#if anyActivity}<th>{t('wActivity')}</th>{/if}</tr></thead><tbody>
  {#each rows as row (row.species.id)}<tr><td><a href={speciesHref(row)}><strong>{commonName(row.species,app.locale)}</strong>{#if row.region==='unusual'} <span class="rare">{t('wUnusual')}</span>{/if}<i class="scientific-name">{row.species.scientific_name}</i></a></td>
    <td>{#each row.models as model}<div>{checkName(model)}: {model.threshold===null?t('wNotCounted'):model.candidate_windows==null?'—':fill('wDetectionCount',{n:model.candidate_windows.toLocaleString(app.locale),days:model.candidate_days??0})}</div>{:else}—{/each}</td>
    <td>{presenceText(row.presence)}</td>
    {#if anyActivity}<td>{activityLine(row.models)}</td>{/if}</tr>{/each}
</tbody></table></div>{/snippet}
<div class="page">
  <div class="crumbs"><a href={resolve('/datasets')}>{t('uBackSites')}</a></div>
  <div class="page-header"><div>
    <h1>{result?.site.name??siteOf(datasetOf(id))?.name??t('wResults')}</h1>{#if result}<p>{dayRange(result.start_date,result.end_date)}{fill('wDaysSpan',{n:days})}</p>{/if}</div></div>
  {#if error}<p class="error" role="alert">{t(error)}</p>{/if}
  {#if result}
    {#if (Date.parse(result.last_date)-Date.parse(result.first_date))/86400000>=366}<label class="year">{t('uYear')}<select value={first.slice(0,4)} onchange={e=>goto(`${resolve(`/datasets/${id}`)}?${rangeQuery(e.currentTarget.value+'-01-01',e.currentTarget.value+'-12-31')}`)}>{#each result.years as year}<option value={String(year)}>{year}</option>{/each}</select></label>{/if}
    {#if result.location_stale}<p class="notice" role="status">{t('location_reanalysis')}</p>{/if}
    {#if result.species.length&&result.analysed_recordings===result.records&&!result.location_stale}<section class="panel next-step">
      <p class="status"><strong>{t(!next?'wNextExport':groups.confirmed.length?'wNextMore':'wNextListen')}</strong></p>
      <p>{fill('wProgress',{total:result.species.length,confirmed:groups.confirmed.length,missed:groups.missed.length})}</p>
      {#if left.length}<p class="muted">{fill('wWorkload',{n:left.length,confirmed:t('wGroupConfirmed'),check:t('wGroupCheck'),time:effort.time,each:workload(Math.round(leftSounds/left.length)).time})}</p>{/if}
      <div class="actions">{#if next}<Button variant="primary" href={speciesHref(next)}>{fill('wNextOpen',{name:commonName(next.species,app.locale)||next.species.scientific_name})}</Button>{/if}
        <Button variant={next?'default':'primary'} href={reports}>{t('wExport')}</Button>
        {#if saved}<Button href={`${reports}${range?'&':'?'}saved=1`}>{fill('wSavedReports',{n:saved})}</Button>{/if}</div></section>{/if}
    <section class="panel stack"><div class="section-heading"><div class="stat-row"><span>{fill('wRecordingsAnalysed',{analysed:result.analysed_recordings,records:result.records})}</span>
      <span>{fill('wTotalLength',{duration:duration(result.recorded_seconds)})}</span>
      <!-- While analysis runs, only the running state below is shown. -->
      {#if !jobHere}<span>{t(result.analysed_recordings===result.records?'wComplete':result.analysed_recordings?'wPartial':'cell_unanalysed')}</span>{/if}</div></div>
      {#if result.mixed_models}<p class="notice">{t('wModelVersions')}</p>{/if}
      <!-- Old results the user chose to analyse again (UpgradeQuestion) wait here until that analysis has run. -->
      {#if redoLeft&&!jobHere}<p class="notice">{fill('upLeft',{n:redoLeft})}</p>{/if}
      {#if !jobHere&&siteJobs[0]?.status==='failed'&&(unanalysed>0||redoLeft)}<p class="error" role="alert">{t('upFailed')}</p>{/if}
      <!-- Before and during analysis the box is already there, so progress does not push the page around. -->
      {#if jobHere||unanalysed>0}<div class="status-box" role="status">
        {#if jobHere}<JobStatus job={jobHere}/>{:else}<p><strong>{fill('wAnalyzeNeeded',{n:unanalysed})}</strong></p><p class="muted">{t('analyzeAllHint')}</p>{/if}</div>{/if}
      <div class="actions">
        {#if result.mixed_models||unanalysed>0||redoLeft}<Button variant={unanalysed>0?'primary':'default'} pending={analyze.pending} disabled={!!job} onclick={()=>analyze.run()}>{t('analyzeAll')}</Button>{/if}
        <Button href={`${resolve('/datasets/new')}?site=${result.site.id}&return=${encodeURIComponent(`/datasets/${id}${range}`)}`}>{t('uAddRecordings')}</Button><Button href={resolve(`/datasets/${id}/recordings`)}>{t('wViewRecordings')}</Button></div>
      {#if (result.mixed_models||unanalysed>0||redoLeft)&&!job&&estimate!=null}<p class="muted">{fill('analysisEstimate',{time:roughTime(estimate)})}
        {#if suggestFaster}{t('analysisFaster')} · <a href={`${resolve('/settings')}?return=${encodeURIComponent(`/datasets/${id}${range}`)}`}>{t('navSettings')}</a>{/if}</p>{/if}
    </section>
    <!-- Ways into the sounds other than the species list. -->
    <div class="entries"><a class="panel entry" href={resolve(`/datasets/${id}/explore`)}><strong>{t('eEntry')} ›</strong>{t('eEntryHint')}</a>
      {#if heardTotal}<a class="panel entry" href={`${resolve(`/datasets/${id}/heard`)}${range}`}><strong>{fill('hdSiteLink',{n:heardTotal})} ›</strong>{t('hdSiteHint')}</a>{/if}</div>
    {#if result.models.length||result.species.length}<section class="panel"><div class="section-heading"><h2>{t('wSpecies')}</h2><Button href={`${resolve(`/datasets/${id}/search`)}${range}`}>{t('sFindMissing')}</Button></div>
      <p class="muted">{t('wOverviewHint')}</p><p class="muted">{t('wDetectionCountHint')}</p>{#if aiNames}<p class="muted">{fill('wAINames',{list:aiNames})}</p>{/if}{#if result.species.length&&!anyActivity}<p class="muted">{t('wActivityNoneAll')}</p>{/if}
      {#if result.species.some(row=>activity(row.models)==='undecided')}<p class="muted">{t('wCutoffMeaning')}</p>{/if}
      {#if loading}<p role="status"><Spinner/> {t('wPreparing')}</p>{/if}
      {#each order as key}{@const rows=groups[key]}{#if rows.length}
        {#if key==='few'||key==='rare'}<details class="group" open={folds[key]??stage===key} ontoggle={e=>fold(key,e.currentTarget.open)}><summary><h3>{t(titles[key])} · {fill('wSpeciesCount',{n:rows.length})}</h3></summary><p class="notice">{key==='few'?fill('wFewHint',{n:fewLine}):t('wRareHint')}</p>{@render table(rows)}</details>
        {:else}<h3 class="group">{t(titles[key])} · {fill('wSpeciesCount',{n:rows.length})}</h3>{#if key==='missed'}<p class="muted">{t('wMissedHint')}</p>{:else if key==='check'}<p class="muted">{fill('wCheckHint',{n:fewLine})}</p>{/if}{@render table(rows)}{/if}
      {/if}{/each}
      {#if !result.species.length}<p>{t(result.models.length?'wNoSpecies':'wNoAnalysis')}</p>{/if}
    </section>
    {#if rollups?.families.length||rollups?.pending}<section class="panel">{#if rollups.pending}<p class="notice" role="status">{fill('ruPending',{n:rollups.pending.toLocaleString(app.locale)})}</p>{/if}<details class="rollup-box" open={folds.rollups??false} ontoggle={e=>fold('rollups',e.currentTarget.open)}>
      <summary><h2>{fill('ruBoxOpen',{n:rollupTotal.toLocaleString(app.locale)})}</h2></summary>
      <p>{t('ruBoxLead')} <strong>{t('ruBoxFamily')}</strong> {t('ruBoxHint')}</p>
      <div class="table-wrap"><table class="rollups"><thead><tr><th>{t('ruColFamily')}</th><th>{t('ruColSounds')}</th><th>{t('ruColGuess')}</th><th></th></tr></thead><tbody>
        {#each rollups.families as row (row.family?.id??NO_JAPAN)}<tr><td><strong>{rollupTitle(row.family)}</strong>{#if row.family}<i class="scientific-name">{row.family.scientific_name}</i>
          {:else}{fill((row.families??0)>(row.examples?.length??0)?'ruNoneFamilies':'ruNoneFamiliesAll',{names:(row.examples??[]).map(familyName).join(listSep),n:row.families??0})}{/if}</td>
          <td>{row.sounds>row.left?fill('ruSoundsChecked',{n:row.sounds.toLocaleString(app.locale),checked:row.sounds-row.left}):fill('ruSounds',{n:row.sounds.toLocaleString(app.locale)})}</td>
          <td>{row.guesses.map(speciesName).join(listSep)}</td>
          <td><Button href={`${resolve(`/datasets/${id}/rollups/${row.family?.scientific_name??NO_JAPAN}`)}${range}`}>{t('ruListen')}</Button></td></tr>{/each}
      </tbody></table></div></details></section>{/if}
    <section class="panel stack"><h2>{t('sFindMissing')}</h2><p>{t('sFindMissingHint')}</p>
      <div><Button variant={!result.species.length&&!unanalysed?'primary':'default'} href={`${resolve(`/datasets/${id}/search`)}${range}`}>{t('sFindByExample')}</Button></div></section>{:else}<p>{t('wNoAnalysis')}</p>{/if}
  {:else if loading}<p role="status"><Spinner/> {t('wPreparing')}</p>{/if}
</div>
<style>.year{max-width:180px}td a{display:block;min-height:44px;text-decoration:none}td a strong{text-decoration:underline}.table-wrap{margin-top:8px}td{vertical-align:middle}.group{margin-top:24px}details.group>summary{cursor:pointer}details.group>summary h3{display:inline}.next-step p{margin:0 0 12px}table{table-layout:fixed}col.name{width:28%}col.state{width:22%}table.rollups{table-layout:auto}table.rollups td:last-child{text-align:right}td{overflow-wrap:break-word}
  .entries{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}.entry{display:block;padding:16px 20px;color:inherit;text-decoration:none}.entry:hover{background:rgb(var(--stone-200))}
  .entry strong{display:block;font-size:18px;color:rgb(var(--primary-700));text-decoration:underline}
  .rollup-box>summary{min-height:44px;padding:10px 0;cursor:pointer}.rollup-box>summary h2{display:inline}.rollup-box>p{margin:8px 0;font-size:16px}</style>

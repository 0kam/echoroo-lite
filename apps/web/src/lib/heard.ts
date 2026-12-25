import { app, t } from './app.svelte';
import type { AudioSource } from './AudioRegion.svelte';
import { commonName, type Species } from './species';
import { fill } from './workflow';

export type Verdict = 'present' | 'absent' | 'unknown';
export type Taxon = Species & { rank?: 'family' | 'none' };
export type Counts = Record<Verdict, number>;
export type AiState = { state: 'made'; round: number; usable: boolean } | { state: 'ready' | 'needed'; needed: number; material: number } | { state: 'family' };
export type HeardSummary = { rows: { species: Taxon; site: Counts; all: Counts; ai: AiState | null }[]; no_bird: { site: number; all: number };
  total: { site: number; all: number }; requirements: { total: number; each: number } };
export type HeardRecord = { id: number; test?: boolean; species: Taxon; verdict: Verdict; screen: string; extra: boolean; recording_id: number;
  start_s: number; end_s: number; created_at: string; local_time: string; source: AudioSource };
export type HeardList = { total: number; rows: HeardRecord[]; site: { name: string; timezone: string };
  options: { species: Taxon[]; screens: string[]; days: string[] } };
export type HeardSound = { file: string; local_time: string; start_s: number; end_s: number; source: AudioSource;
  now: HeardRecord[]; history: (HeardRecord & { current: boolean; current_id: number })[] };
export type Other = { species: Taxon; removable: boolean };
export type Choices = { species: (Taxon & { rare: boolean; detected?: number | null })[]; families: (Taxon & { detected?: number | null })[] };
export type SearchExamples = { examples: HeardRecord[]; heard: number; mixed: number;
  mixed_example: { local_time: string; species: Taxon[] } | null };

/** A species' name in the app's language, or its scientific name. */
export const speciesName = (species: Species) => commonName(species, app.locale) || species.scientific_name;
/** "キツツキ科の一種": a person's answer that stops at the family; without a family name in this language, its scientific name. */
export const familyLabel = (family: Species) => fill('ruFamilyOf', { name: family.common_names[app.locale] || family.scientific_name });
/** A species' name, "キツツキ科の一種" for an answer that stops at the family, or "鳥の声がしない" (rank 'none'). */
export const taxonName = (taxon: Taxon) => taxon.rank === 'none' ? t('ruNotBird') : taxon.rank === 'family' ? familyLabel(taxon) : speciesName(taxon);
/** "ヒガラ：聞こえた", or "鳥の声がしない" alone (in history, taken back once a species was heard). */
export const recordText = (record: { species: Taxon; verdict: Verdict }) => record.species.rank === 'none' && record.verdict === 'present' ? t('ruNotBird')
  : fill('hdRecord', { name: taxonName(record.species), verdict: record.species.rank === 'none' ? t('hdTakenBack') : verdictText(record.verdict) });
/** "聞こえた" / "聞こえなかった" / "わからなかった". */
export const verdictText = (verdict: Verdict) => t(`hdV_${verdict}`);
/** The screen an answer was recorded on, in that screen's own name. */
export const screenName = (screen: string, extra = false) => {
  const name = t(['species_mark', 'validation', 'training', 'sound_map', 'rollup_fix', 'review', 'import'].includes(screen) ? `hdScreen_${screen}` : 'hdScreen_other');
  return extra && screen !== 'review' ? fill('hdScreenExtra', { screen: name }) : name;
};

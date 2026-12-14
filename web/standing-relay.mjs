import { SHA } from './config.mjs';
import { readLocalEvidence } from './local-evidence.mjs';

const matches = (pattern, value) => typeof value === 'string' && pattern.test(value);
const id = (value) => matches(/^[1-9][0-9]{0,18}$/, value);

export function readStandingRelay(path) {
  return readLocalEvidence(path, (item) => {
    if (item?.schema_version !== 1 || item.kind !== 'standing-relay' ||
        !matches(/^[a-z0-9][a-z0-9-]{0,63}$/, item.repository) ||
        !matches(SHA, item.candidate_sha) ||
        !['pending', 'refused', 'landed'].includes(item.state)) return null;

    const landed = item.state === 'landed';
    const pendingPublication = item.state === 'pending' && item.reason === 'publication_not_yet_observed';
    const verified = landed || pendingPublication;
    if (landed && (item.main !== item.candidate_sha || item.reason !== undefined)) return null;
    if (!landed && (item.main !== undefined || !matches(/^[a-z][a-z0-9_]{0,79}$/, item.reason))) return null;
    const hasRun = ['run_id', 'run_attempt', 'job_id'].some((field) => item[field] !== undefined);
    if (verified !== hasRun || (hasRun && (!id(item.run_id) || item.run_attempt !== 1 || !id(item.job_id)))) {
      return null;
    }
    return {
      repository: item.repository,
      candidate: item.candidate_sha,
      state: item.state,
      reason: item.reason ?? null,
      run: item.run_id ?? null,
      attempt: item.run_attempt ?? null,
      job: item.job_id ?? null,
      receiptVerified: verified,
      publication: landed ? 'landed' : pendingPublication ? 'pending' : 'unrecorded',
      main: item.main ?? null,
    };
  });
}

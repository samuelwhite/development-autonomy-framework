import { closeSync, constants, fstatSync, openSync, readSync } from 'node:fs';
import { SHA } from './config.mjs';

const limit = 8192;
const atom = /^[a-zA-Z0-9_.-]{1,120}$/;
const document = /^docs\/(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\/)*[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.md$/;
const python = /^src\/(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\/)*[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.py$/;
const pythonCandidate = 'scripts/homeci_candidate.py';
const states = ['publishing', 'verifying', 'running', 'queued', 'blocked', 'finished', 'review'];
const conclusions = ['success', 'failure', 'cancelled', 'skipped', 'timed_out', 'neutral',
  'action_required', 'stale', 'startup_failure'];
const integer = (value) => Number.isSafeInteger(value) && value > 0;
const matches = (pattern, value) => typeof value === 'string' && pattern.test(value);
const repositoryKey = (value) => typeof value === 'string' ? value.toLowerCase() : null;
const reason = (value) => matches(/^[a-z_]{1,80}$/, value) ? value : null;

function pythonHistory(items) {
  if (!Array.isArray(items) || !items.length || items.length > 8 || items[0]?.sequence !== 1) return null;
  const history = [];
  for (const item of items) {
    if (!integer(item?.sequence) || item.sequence <= (history.at(-1)?.sequence ?? 0) ||
        !['accepted', 'pending', 'blocked'].includes(item.state)) return null;
    const run = integer(item.run_id) ? item.run_id : null;
    const runAttempt = run && item.run_attempt === 1 ? 1 : null;
    const job = runAttempt && integer(item.job_id) ? item.job_id : null;
    const runner = runAttempt && item.runner === 'home-ci-01' ? item.runner : null;
    const conclusion = runAttempt && conclusions.includes(item.run_conclusion) ? item.run_conclusion : null;
    if (item.state === 'accepted' && (!job || !runner || conclusion !== 'success')) return null;
    history.push({
      sequence: item.sequence, state: item.state, reason: reason(item.reason), run, runAttempt, job, runner,
      conclusion, merged: item.pr_state === 'merged',
      mergeTreeMatches: item.pr_state === 'merged' && typeof item.merge_tree_matches_candidate === 'boolean'
        ? item.merge_tree_matches_candidate : null,
    });
  }
  return history;
}

export function readDocumentPilot(path, repositories) {
  if (!path) return undefined;
  let descriptor;
  try {
    descriptor = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    if (!fstatSync(descriptor).isFile()) return null;
    const bytes = Buffer.alloc(limit + 1);
    const size = readSync(descriptor, bytes);
    if (!size || size > limit) return null;
    const item = JSON.parse(bytes.subarray(0, size).toString('utf8'));
    const codeRehearsal = item?.kind === 'code-rehearsal';
    const pythonPilot = item?.kind === 'python-pilot';
    const simulated = codeRehearsal || item?.kind === 'document-rehearsal';
    const repository = repositoryKey(item?.repository);
    if (item?.schema_version !== 1 || !repositories.some(r => r.repository === repository) ||
        (item.kind !== undefined && !simulated && !pythonPilot) ||
        !matches(atom, item.task) || !matches(atom, item.attempt) ||
        !(pythonPilot ? item.file === pythonCandidate : matches(codeRehearsal ? python : document, item.file)) ||
        item.file.length > 240 || !matches(SHA, item.candidate_sha) ||
        (!pythonPilot && !states.includes(item.state))) return null;
    const validator = repositories.find(r => r.visibility === 'private' &&
      r.repository === repositoryKey(item.validator_repository))?.repository;
    const history = pythonPilot && pythonHistory(item.history);
    if (pythonPilot && (!validator || !history || !matches(SHA, item.workflow_revision) ||
        !integer(item.workflow_id) || !integer(item.draft_pr) || !matches(/^[a-f0-9]{64}$/, item.task_sha256))) return null;
    const latest = history && history.at(-1);
    const run = validator && integer(item.run_id) ? item.run_id : null;
    const attempt = run && item.run_attempt === 1 ? 1 : null;
    return {
      task: item.task, attempt: item.attempt, file: item.file, candidate: item.candidate_sha,
      ...((simulated || pythonPilot) && { kind: item.kind }),
      taskSha: matches(/^[a-f0-9]{64}$/, item.task_sha256) ? item.task_sha256 : null,
      workflowRevision: validator && matches(SHA, item.workflow_revision) ? item.workflow_revision : null,
      workflowId: validator && integer(item.workflow_id) ? item.workflow_id : null,
      state: item.state, reason: reason(item.reason),
      pr: integer(item.draft_pr) ? item.draft_pr : null,
      repository, validator, run, runAttempt: attempt,
      job: attempt && integer(item.job_id) ? item.job_id : null,
      runner: attempt && matches(atom, item.runner) ? item.runner : null,
      conclusion: attempt && conclusions.includes(item.conclusion) ? item.conclusion : null,
      ...(latest && { ...latest, history, state: { accepted: 'review', pending: 'running', blocked: 'blocked' }[latest.state] }),
    };
  } catch {
    return null;
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

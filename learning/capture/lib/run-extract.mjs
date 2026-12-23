#!/usr/bin/env node
/**
 * run-extract.mjs — stdin pipeline runner for learnings-capture-cron.sh.
 *
 * Reads a chat log chunk from stdin, runs extract → dedup → sanitize,
 * and (unless --dry-run) appends each surviving event to episodes.jsonl
 * under file lock.
 *
 * Output to stdout (always): one JSON summary line:
 *   {"extracted": N, "deduped": M, "written": K, "skippedSanitize": S}
 *
 * Output to stderr: error/debug messages (so the shell wrapper can log them
 * separately from the summary).
 *
 * Exit codes:
 *   0  success (even if 0 events written)
 *   1  fatal error (lock acquire timeout, IO failure)
 *   2  bad CLI args
 */

import { readFileSync } from 'node:fs';
import { extractCorrections, lastNDedupKeys } from './extract.mjs';
import { sanitizeEpisode } from './sanitize.mjs';
import { appendJsonlAtomic } from './lock.mjs';

function parseArgs(argv) {
  const args = { dryRun: false, episodesPath: '', lockPath: '', source: 'chat.log' };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--dry-run') args.dryRun = true;
    else if (a === '--episodes-path') args.episodesPath = argv[++i];
    else if (a === '--lock-path') args.lockPath = argv[++i];
    else if (a === '--source') args.source = argv[++i];
    else {
      process.stderr.write(`run-extract: unknown arg ${a}\n`);
      process.exit(2);
    }
  }
  if (!args.episodesPath || !args.lockPath) {
    process.stderr.write('run-extract: --episodes-path and --lock-path are required\n');
    process.exit(2);
  }
  return args;
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString('utf8');
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const logText = await readStdin();

  const events = extractCorrections(logText, {
    source: args.source,
    agent: process.env.AGENT_NAME || 'agent',
    ownerId: process.env.CAPTURE_OWNER_ID || '',
    agentTags: process.env.CAPTURE_AGENT_TAGS || 'agent|claude',
    voice: process.env.CAPTURE_VOICE === '1',
  });
  const extracted = events.length;

  // Cross-run dedup against last 100 episodes
  const known = await lastNDedupKeys(args.episodesPath, 100);
  const fresh = events.filter((e) => {
    const k = e?.metadata?.dedupKey;
    return typeof k === 'string' && !known.has(k);
  });
  const deduped = extracted - fresh.length;

  // Sanitize fail-closed: any throw on a single event drops only that event
  const sanitized = [];
  let skippedSanitize = 0;
  for (const ev of fresh) {
    try {
      sanitized.push(sanitizeEpisode(ev));
    } catch (err) {
      skippedSanitize++;
      process.stderr.write(`run-extract: sanitize failed, skipping event: ${err.message}\n`);
    }
  }

  let written = 0;
  let failed = 0;
  const errors = [];
  if (!args.dryRun && sanitized.length > 0) {
    for (const ev of sanitized) {
      try {
        await appendJsonlAtomic(args.episodesPath, args.lockPath, ev);
        written++;
      } catch (err) {
        failed++;
        const msg = `append failed: ${err.message}`;
        errors.push(msg);
        process.stderr.write(`run-extract: ${msg}\n`);
      }
    }
  } else if (args.dryRun) {
    // Dry-run: print events to stdout AFTER summary so caller can grep both.
    // Use a stable shape: each event as one JSON line prefixed with EVENT:
    for (const ev of sanitized) {
      process.stdout.write(`EVENT: ${JSON.stringify(ev)}\n`);
    }
  }

  // Exit non-zero on partial failure so the
  // bash wrapper does NOT advance the offset. Loss accounting:
  //   accounted = written + deduped + skippedSanitize
  //   if accounted < extracted -> some events neither written nor reasonably
  //   skipped -> treat as failure.
  const accounted = written + deduped + skippedSanitize;
  const partialFailure = !args.dryRun && (failed > 0 || accounted < extracted);

  process.stdout.write(JSON.stringify({
    extracted,
    deduped,
    written,
    skippedSanitize,
    failed,
    errors,
    accounted,
    partialFailure,
    dryRun: args.dryRun,
  }) + '\n');

  if (partialFailure) {
    process.exit(1);
  }
}

main().catch((err) => {
  process.stderr.write(`run-extract: fatal: ${err.stack || err.message}\n`);
  process.exit(1);
});

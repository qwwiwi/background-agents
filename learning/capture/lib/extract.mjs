/**
 * extract.mjs -- correction events from the log of your chat gateway.
 *
 * Reads a chunk of the log (typically `[last_offset, current_size)`), scans for corrections of
 * the owner and returns episode-shaped objects ready to append to episodes.jsonl.
 *
 * Expected log lines (adapt the two regexes below to your gateway):
 *   YYYY-MM-DD HH:MM:SS [<agent tag>] ... user=<owner id> ... src=own_text: <what the owner wrote>
 *   YYYY-MM-DD HH:MM:SS [<agent tag>] ... replied chat=<...>
 *   YYYY-MM-DD HH:MM:SS ... [Voice/audio transcript]: <text>      (only with CAPTURE_VOICE=1)
 *
 * The voice line carries no sender id here: turn it on only when nobody but the owner can send
 * voice messages to the agent.
 */

import crypto from 'node:crypto';
import { open } from 'node:fs/promises';
import { existsSync, statSync } from 'node:fs';

/**
 * Trigger phrases for "the owner is correcting me" (Russian). Case-insensitive, unicode-aware.
 */
export const CORRECTION_RE = new RegExp([
  'не\\s+надо',
  'не\\s+так',
  'не\\s+делай',
  'измени(?:ть)?',
  'поменяй',
  'никогда',
  'всегда',
  'правил[оа]',
  'забудь',
  'убери',
  'нужно\\s+[^.!?\\n]{2,120}',
  'должна\\s+[^.!?\\n]{2,120}',
  'делай\\s+[^.!?\\n]{2,120}',
  'не\\s+люблю',
  'бесит',
  'раздражает',
  'короче',
  'без\\s+emoji',
  'не\\s+говори',
  'пушбэк',
  'возрази',
  'возражай',
].join('|'), 'iu');

/**
 * Compute the dedup key used to detect repeated corrections.
 * @param {string} ownerText
 * @param {string} myActionSummary
 * @returns {string} sha256 hex digest
 */
export function dedupKey(ownerText, myActionSummary) {
  return crypto
    .createHash('sha256')
    .update(`${ownerText}\n${myActionSummary}`)
    .digest('hex');
}

/**
 * Extract correction events from a log chunk.
 *
 * Returns an array of episode-shaped objects (NOT yet sanitized — caller must
 * pass each through sanitizeEpisode() before append).
 *
 * Note: dedup against history is the caller's responsibility — we only dedup
 * within the current chunk by dedupKey. Cross-run dedup uses lastNDedupKeys().
 *
 * @param {string} logText
 * @param {{source?: string, agent?: string, ownerId?: string, agentTags?: string, voice?: boolean}} [opts]
 * @returns {Array<Record<string, unknown>>}
 */
export function extractCorrections(logText, opts = {}) {
  const source = opts.source || 'chat.log';
  const agent = opts.agent || 'agent';
  const ownerId = opts.ownerId || '';
  const tags = String(opts.agentTags || 'agent|claude').split('|').map(escapeRe).join('|');
  if (!ownerId) throw new Error('CAPTURE_OWNER_ID is not set');

  const lines = String(logText || '').split(/\r?\n/);
  const events = [];
  const seenInChunk = new Set();
  let lastAssistant = '';

  // The log may carry several agents: the most recent reply of any of them is the best
  // context available at cron time.
  const repliedRe = new RegExp(`\\[(?:${tags})\\][^\\n]*replied chat=`);
  const ownerTextRe = new RegExp(
    `\\[(?:${tags})\\][^\\n]*user=${escapeRe(ownerId)}(?!\\d)[^\\n]*src=own_text:`,
  );
  const voiceStartRe = /\[Voice\/audio transcript\]:/;
  const tsLineRe = /^\d{4}-\d{2}-\d{2} /;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    if (repliedRe.test(line)) {
      lastAssistant = line.slice(0, 500);
      continue;
    }

    const isOwnerText = ownerTextRe.test(line);
    const isVoiceStart = Boolean(opts.voice) && voiceStartRe.test(line);
    if (!isOwnerText && !isVoiceStart) continue;

    let ownerText = isOwnerText
      ? line.replace(/^.*src=own_text:\s*/, '')
      : line.replace(/^.*\[Voice\/audio transcript\]:\s*/, '');

    if (isVoiceStart) {
      // Voice transcripts span up to ~3 continuation lines until the next
      // timestamped log entry. Consume them and advance i.
      for (let j = i + 1; j < Math.min(lines.length, i + 4); j++) {
        if (tsLineRe.test(lines[j])) break;
        ownerText += '\n' + lines[j];
        i = j;
      }
    }

    if (!CORRECTION_RE.test(ownerText)) continue;

    const myActionSummary = lastAssistant || 'previous agent action unavailable in the log';
    const key = dedupKey(ownerText, myActionSummary);

    // Within-chunk dedup: same key from overlapping read windows.
    if (seenInChunk.has(key)) continue;
    seenInChunk.add(key);

    events.push({
      ts: new Date().toISOString(),
      type: 'correction',
      agent,
      source: 'owner',
      context: myActionSummary,
      error: ownerText.slice(0, 1000),
      rule: ownerText.slice(0, 1000),
      impact: 'medium',
      tags: ['auto-captured', 'chat-correction'],
      status: 'active',
      freq: 1,
      metadata: { source, dedupKey: key },
    });
  }

  return events;
}

/**
 * Read the last N dedup keys from episodes.jsonl. Used to suppress duplicates
 * across cron runs without loading the whole file.
 *
 * Reads only the tail of the file (last ~512KB) to bound memory.
 *
 * @param {string} episodesJsonlPath
 * @param {number} N max keys to return (most recent first)
 * @returns {Promise<Set<string>>}
 */
export async function lastNDedupKeys(episodesJsonlPath, N = 100) {
  const keys = new Set();
  if (!existsSync(episodesJsonlPath)) return keys;

  const st = statSync(episodesJsonlPath);
  if (st.size === 0) return keys;

  const TAIL_BYTES = 512 * 1024;
  const start = Math.max(0, st.size - TAIL_BYTES);
  const len = st.size - start;
  const fh = await open(episodesJsonlPath, 'r');
  let buf;
  try {
    buf = Buffer.alloc(len);
    await fh.read(buf, 0, len, start);
  } finally {
    await fh.close();
  }
  const text = buf.toString('utf8');
  const lines = text.split('\n').filter(Boolean);
  // walk from newest (end) back so we collect freshest keys first
  for (let i = lines.length - 1; i >= 0 && keys.size < N; i--) {
    const line = lines[i];
    // first line of the tail may be a partial record — try parse, skip on fail
    let obj;
    try {
      obj = JSON.parse(line);
    } catch {
      continue;
    }
    const k = obj?.metadata?.dedupKey;
    if (typeof k === 'string' && k.length > 0) {
      keys.add(k);
    }
  }
  return keys;
}

/**
 * @param {string} s
 * @returns {string} regex-escaped
 */
function escapeRe(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

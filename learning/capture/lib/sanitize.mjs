/**
 * sanitize.mjs — fail-closed secret redaction.
 *
 * Applied before episodes.jsonl write and before any LLM prompt construction.
 * Key contract: if any field cannot be sanitized (non-string, recursion failure)
 * the entire episode is rejected by throwing — caller MUST catch and skip.
 *
 * Public API:
 *   - SECRET_REDACTIONS: regex/replacement pairs (read-only).
 *   - sanitizeText(text): apply all redactions to a string.
 *   - sanitizeEpisode(episode): deep-sanitize string fields, return new object.
 */

/**
 * Ten redaction patterns.
 * Order matters: structural patterns (private key block, bearer header, env var
 * style) run before generic high-entropy fallback so the latter does not
 * over-eat already-replaced placeholders.
 *
 * @type {Array<[RegExp, string]>}
 */
export const SECRET_REDACTIONS = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, '[REDACTED:private-key]'],
  [/\bAuthorization:\s*Bearer\s+[A-Za-z0-9._~+/=-]{20,}\b/gi, 'Authorization: Bearer [REDACTED:bearer-header]'],
  [/\b(Bot|bot)?\d{8,12}:[A-Za-z0-9_-]{30,}\b/g, '[REDACTED:telegram-bot-token]'],
  [/\b(sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{32,})\b/g, '[REDACTED:api-key]'],
  [/\b(ghp|github_pat)_[A-Za-z0-9_]{30,}\b/g, '[REDACTED:github-token]'],
  [/\b[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{20,}\b/g, '[REDACTED:jwt]'],
  [/\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASS|API_KEY|PRIVATE_KEY)[A-Z0-9_]*)\s*=\s*["']?[^"'\s]{8,}["']?/gi, '$1=[REDACTED:secret-env]'],
  [/\b(?:password|пароль|token|secret|api key|ключ)\s*(?:is|=|:|это|—|-)?\s*["']?[^"'\s]{8,}["']?/gi, '[REDACTED:prose-secret]'],
  [/\b([a-z][a-z0-9+.-]*:\/\/[^:\s/@]+):([^@\s/]{6,})@/gi, '$1:[REDACTED:uri-password]@'],
  [/\b[A-Za-z0-9+/]{40,}={0,2}\b/g, '[REDACTED:high-entropy]'],
];

/**
 * Multi-line aware patterns — applied in a pre-pass before SECRET_REDACTIONS so
 * that secrets split across lines (JWT segments, base64 blobs, bearer headers
 * with line-wrap) are caught before the contiguous patterns above run.
 *
 * Each pattern uses `\s` to span whitespace/newlines. Replacements zap the
 * whole multi-line span. Markers are intentionally distinct from
 * SECRET_REDACTIONS markers so audit logs can tell which pre-pass ate which.
 *
 * The default JS regex `.` does not cross newlines,
 * so a JWT or base64 token split across lines slipped past the contiguous
 * patterns above. These patterns explicitly span whitespace runs.
 *
 * @type {Array<[RegExp, string]>}
 */
export const MULTILINE_SECRET_REDACTIONS = [
  // JWT split across whitespace/newlines: header.payload.signature with
  // optional whitespace around the dots and inside segments.
  [/\b[A-Za-z0-9_-]{8,}\s*\.\s*[A-Za-z0-9_-]{8,}\s*\.\s*[A-Za-z0-9_-]{20,}\b/g, '[REDACTED:jwt-multiline]'],
  // Bearer header followed by token wrapped across lines.
  [/\bAuthorization:\s*Bearer\s+(?:[A-Za-z0-9._~+/=-]+\s+){1,}[A-Za-z0-9._~+/=-]{8,}/gi, 'Authorization: Bearer [REDACTED:bearer-multiline]'],
  // Long base64 blob with embedded whitespace/newlines (≥3 runs of >=16
  // base64 chars). Conservative to avoid eating ordinary multi-paragraph prose.
  [/\b(?:[A-Za-z0-9+/]{16,}\s+){2,}[A-Za-z0-9+/]{16,}={0,2}\b/g, '[REDACTED:high-entropy-multiline]'],
];

/**
 * Apply all SECRET_REDACTIONS to a string. Throws on non-string input
 * (fail-closed contract — caller must catch).
 *
 * @param {string} text
 * @returns {string}
 */
// Matches any placeholder we have inserted so subsequent rules cannot eat
// the literal word `token`/`secret`/`password` baked into the marker text.
const PLACEHOLDER_RE = /\[REDACTED:[a-z-]+\]/g;

export function sanitizeText(text) {
  if (typeof text !== 'string') {
    throw new TypeError(`sanitizeText: expected string, got ${typeof text}`);
  }
  let out = text;
  // Pre-pass: zap multi-line-wrapped secrets first so contiguous patterns
  // below see clean spans. Same
  // split-on-placeholder protection as SECRET_REDACTIONS to avoid eating our
  // own markers.
  for (const [re, repl] of MULTILINE_SECRET_REDACTIONS) {
    const parts = out.split(PLACEHOLDER_RE);
    const placeholders = out.match(PLACEHOLDER_RE) || [];
    const rewritten = parts.map((p) => p.replace(re, repl));
    let stitched = '';
    for (let i = 0; i < rewritten.length; i++) {
      stitched += rewritten[i];
      if (i < placeholders.length) stitched += placeholders[i];
    }
    out = stitched;
  }
  for (const [re, repl] of SECRET_REDACTIONS) {
    // Split on existing placeholders, apply rule only to non-placeholder spans,
    // then re-stitch. This prevents placeholder text (which contains the
    // literal words `token`/`secret`/`password`) from cascading through later
    // rules and producing nested-marker output.
    const parts = out.split(PLACEHOLDER_RE);
    const placeholders = out.match(PLACEHOLDER_RE) || [];
    const rewritten = parts.map((p) => p.replace(re, repl));
    let stitched = '';
    for (let i = 0; i < rewritten.length; i++) {
      stitched += rewritten[i];
      if (i < placeholders.length) stitched += placeholders[i];
    }
    out = stitched;
  }
  return out;
}

/**
 * Recursively sanitize all string values in an episode-like object.
 * Returns a NEW object (input not mutated). Throws on:
 *   - non-object input
 *   - any non-string value where a string is expected (we walk recursively
 *     so this only fires on object-shaped fields with non-serializable types)
 *
 * Caller MUST wrap in try/catch and skip the episode on throw — that is the
 * fail-closed default.
 *
 * @param {Record<string, unknown>} episode
 * @returns {Record<string, unknown>}
 */
// Field paths that hold internal hashes/identifiers (not user content) and
// must NOT be sanitized — otherwise their value mutates and breaks dedup.
// Format: dot-joined path, e.g. 'metadata.dedupKey'.
const SANITIZE_BYPASS = new Set([
  'metadata.dedupKey',
  'id',
  'ts',
]);

export function sanitizeEpisode(episode) {
  if (episode === null || typeof episode !== 'object' || Array.isArray(episode)) {
    throw new TypeError('sanitizeEpisode: expected object');
  }
  return walk(episode, '');
}

/**
 * @param {unknown} value
 * @param {string} path dot-joined key path from root (empty for root)
 * @returns {unknown}
 */
function walk(value, path) {
  if (value === null || value === undefined) {
    return value;
  }
  if (typeof value === 'string') {
    if (SANITIZE_BYPASS.has(path)) return value;
    return sanitizeText(value);
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((v, i) => walk(v, `${path}[${i}]`));
  }
  if (typeof value === 'object') {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      const childPath = path ? `${path}.${k}` : k;
      out[k] = walk(v, childPath);
    }
    return out;
  }
  // function, symbol, bigint — fail-closed
  throw new TypeError(`sanitizeEpisode: unsupported field type ${typeof value}`);
}

// 2026-12-16: @upstash/redis SDK 대체 — Upstash REST API 직접 호출 최소 클라이언트.
// Vercel이 12-10부터 Edge Function의 @upstash/redis 참조를 "unsupported modules"로 거부해
// push-api 배포가 전부 실패(12-11~). package.json이 .gitignore라 git 빌드엔 SDK가 설치될 길도 없었다.
// SDK가 하던 일(REST POST + JSON 직렬화 + read-your-writes sync token)만 fetch로 재현한다.
// 호환: SDK처럼 문자열은 그대로, 객체는 JSON.stringify 저장 / 읽을 땐 JSON.parse 시도 후 실패 시 원문.
// 사용 명령: GET · SET [NX] [EX] · DEL · SCAN MATCH COUNT · MGET

// Upstash는 읽기가 복제본에서 처리될 수 있어, 직전 쓰기를 같은 인스턴스의 다음 읽기가 보도록
// 응답의 upstash-sync-token을 다음 요청에 되돌려준다 (SDK 기본 동작, Codex 리뷰 반영).
let syncToken = '';

async function cmd(...args) {
  const url = process.env.KV_REST_API_URL;
  const token = process.env.KV_REST_API_TOKEN;
  if (!url || !token) throw new Error('KV_REST_API_URL / KV_REST_API_TOKEN missing');
  const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
  if (syncToken) headers['upstash-sync-token'] = syncToken;
  const r = await fetch(url, { method: 'POST', headers, body: JSON.stringify(args) });
  let j;
  try { j = await r.json(); } catch { j = null; }
  if (!r.ok || !j || typeof j !== 'object' || j.error || !('result' in j)) {
    throw new Error(`upstash ${args[0]} failed: ${(j && j.error) || `HTTP ${r.status}, 응답 형식 오류`}`);
  }
  const st = r.headers.get('upstash-sync-token');
  if (st) syncToken = st;
  return j.result;
}

function encode(v) {
  return typeof v === 'string' ? v : JSON.stringify(v);
}

function decode(v) {
  if (v === null || v === undefined) return null;
  if (typeof v !== 'string') return v;
  try { return JSON.parse(v); } catch { return v; }
}

export const redis = {
  async get(key) {
    return decode(await cmd('GET', key));
  },
  // 반환: 'OK' | null (NX 조건 실패)
  async set(key, value, opts = {}) {
    const args = ['SET', key, encode(value)];
    if (opts.nx) args.push('NX');
    if (opts.ex) args.push('EX', String(opts.ex));
    return cmd(...args);
  },
  async del(key) {
    return cmd('DEL', key);
  },
  // 반환: [nextCursor(string), keys[]]
  async scan(cursor, opts = {}) {
    const args = ['SCAN', String(cursor)];
    if (opts.match) args.push('MATCH', opts.match);
    if (opts.count) args.push('COUNT', String(opts.count));
    const [next, keys] = await cmd(...args);
    return [String(next), Array.isArray(keys) ? keys : []];
  },
  async mget(...keys) {
    const res = await cmd('MGET', ...keys);
    return (Array.isArray(res) ? res : []).map(decode);
  },
};

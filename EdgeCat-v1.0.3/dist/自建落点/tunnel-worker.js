/**
 * 隧道落点 · Cloudflare Worker（v1.23.0 · 透明帧中继 + /direct 自连 + 公用反代兜底 + 多落点）
 *
 * v1.18.0 给 /direct 加了一条兜底腿：客户端在入口上加 ?proxy=1 时，直连失败
 * （最典型的是「目标是 Cloudflare 自己的网段」，平台直接拒绝）不再报错，而是改连
 * 一台公用反代服务器，把客户端发来的字节原样转过去，由对方按 TLS 的 SNI 转发到
 * 真正目标。等同于 edgetunnel 那套 proxyIP，但**默认关闭**：不写 ?proxy=1 就与
 * v1.17.0 行为完全一致。代价写在 openViaProxy 的注释里（隐私与可用性）。
 *
 * v1.23.0（多落点 + AI 优先美国节点）：
 *   · /tunnel2 接受 ?lp=N，去取 LANDING_URLS 的第 N 项；不带 lp 或越界回落到
 *     LANDING_URL，老配置与老客户端行为完全不变。
 *   · /direct 接受 ?us=1，反代候选把美国节点提到最前，并单独记一份「上次成功的
 *     美国节点」。实测 AI 站点必须走美国：香港节点 6/6 被 OpenAI 直接 403。
 *
 * v1.16.0 只加了一个入口 /direct：Worker 用 cloudflare:sockets 的 connect()
 * 自己出站到目标，省掉落点那一跳。/tunnel2 一个字节都没改，
 * 两者不共享任何状态，/direct 出问题不影响原有链路。
 * 适用边界见 /direct 段落顶部的说明（CF 网段的站走不了、一请求一连接）。
 *
 * 这个版本做了一件减法：**Worker 不再懂隧道协议**。
 *
 * 之前（v1.14 及以前）Worker 干三件事：解 AES-GCM、解析 hello 里的目标域名、
 * 自己 connect() 出网（不行再回落自建落点）。三件事都有代价：
 *   · 每帧两次 WebCrypto 调用，免费版 10ms CPU 上限下很容易被大流量打满；
 *   · connect() 受 CF「不能连自己网段」限制，两成站点必然失败，只能维护域名表；
 *   · 直连与落点两条路行为不一致（出口 IP、单连接上限、超时预算都不同），
 *     排查时「同一个站时而能开时而不能」大多来自这里。
 *
 * 现在 Worker 只做一根管子：客户端 WS <-> 落点 WS，**二进制帧原样搬，
 * 不解析、不解密、不建 TCP**。于是：
 *   · 数据面不再需要 TUNNEL_TOKEN —— AES-GCM 的密钥只在客户端与落点持有，
 *     Cloudflare 侧彻底看不到明文，也看不到访问了哪个域名（连日志都不可能泄）；
 *   · 不需要 cloudflare:sockets 权限，Worker 没有任何出网能力（除 /resolve）；
 *   · 只有一条出站连接，天然落在 Worker「单请求同时出站 ≤ 6」的限制之内。
 *
 * 代价只有一个，必须写清楚：
 *   Workers 的 WebSocket.send() 没有背压，慢的一端会让待发队列在内存里堆积。
 *   本文件用 bufferedAmount 做**持续超水位检测**（见 guard()），把「悄悄涨到 OOM
 *   然后整条 isolate 被杀」变成「明确断开 + 一行日志」。对经典隧道
 *   （裸 TCP，无流控）它是唯一的安全阀。
 *
 * 部署：
 *   npx wrangler deploy tunnel-worker.js --name tunnel
 *   npx wrangler secret put TUNNEL_TOKEN     # 仅 /resolve 用
 * 变量见 wrangler.worker.toml。
 */

const enc = new TextEncoder();
const dec = new TextDecoder();

/* ============================ 配置 ============================ */

// 单方向待发队列的水位。超过并持续 STALL_MS 不回落就断开。
//
// 这两个数是从实测里反推出来的，不是拍脑袋（详细数据见 V1.15.0 验收文档）：
//   · 「客户端 WS 收」这个方向，workerd 自带约 18.6 MiB 的内部缓冲，
//     堆满后会暂停向上游派发消息——也就是说这个方向**有**背压，
//     24 MiB 的水位正常永远碰不到，它只是一个「运行时行为变了」的告警线；
//   · 「落点 WS 发」这个方向没有这层保护（实测 32 MiB 全进了队列）。
//     慢目标 + 快上传会让队列无上限增长，这里的水位就是真正的安全阀；
//   · 3s 是排空窗口：带宽抖动几毫秒就回落，真卡死不会自己好。
//   · 免费版单 isolate 128 MiB，24 MiB × 4 条并发仍在界内。
const HW_DEFAULT = 24 * 1024 * 1024;
const STALL_MS = 3000;
const OPEN_TIMEOUT = 10000;
const HEALTH_TIMEOUT = 8000;

function num(v, dflt) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : dflt;
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj, null, 2), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function isLoopback(h) {
  return ["127.0.0.1", "localhost", "::1", "[::1]"].includes(String(h || "").toLowerCase());
}

/**
 * 落点地址校验。返回 URL 或 null。
 *
 * 只允许 wss://。第二跳（Worker -> 落点）如果退化成 ws://，则整个链路上
 * Worker 与落点之间都是明文——含令牌与全部业务数据——而且 CF 入口之后
 * 还会经过 Render 一侧的中间网元。仅回环地址（本机自测）放行 ws://。
 * 第一跳（客户端 -> Worker）不在本函数约束内：那是本地到边缘，可以由
 * 客户端自行决定 ws/80（抗 SNI 阻断）或 wss/443。
 */
function landingUrl(raw, name) {
  const s = String(raw || "").trim();
  if (!s) return null;
  let u;
  try {
    u = new URL(s);
  } catch {
    console.log(`[cfg] ${name} 不是合法 URL，已忽略`);
    return null;
  }
  if (u.protocol !== "wss:" && !(u.protocol === "ws:" && isLoopback(u.hostname))) {
    console.log(`[cfg] ${name} 必须是 wss://（回环可 ws://），当前 ${u.protocol}，已忽略`);
    return null;
  }
  return u;
}

/**
 * 落点池：v1.23 起支持多个自建落点。
 *
 * 客户端在 /tunnel2 上带 ?lp=N（Landing Preference）指定用第几个落点，
 * Worker 去取 LANDING_URLS 的第 N 项。不带 lp、或 N 越界，一律回落到
 * 原来的 LANDING_URL —— 老客户端、老配置一个字节都不用改。
 */
function landingTargets(env) {
  const raw = String((env && env.LANDING_URLS) || "").trim();
  const list = [];
  if (raw) {
    for (const item of raw.split(/[,\s]+/)) {
      const u = landingUrl(item, "LANDING_URLS");
      if (u) list.push(u);
    }
  }
  if (!list.length) {
    const one = landingUrl(env && env.LANDING_URL, "LANDING_URL");
    if (one) list.push(one);
  }
  return list;
}

/**
 * 按客户端路径选落点，并把目标路径定死。
 *
 * 为什么要改写路径：落点对路径是有约束的（tunnel_server 只认 /tunnel2）。
 * 这些是**部署侧**的知识，不该由客户端记住——
 * 客户端说 /tunnel2，Worker 就发给落点统一走的 /tunnel2。
 * 查询串例外：每次请求自带的查询串必须原样带过去。
 *
 * v1.23：多落点。lp 是客户端指定的下标（?lp=N）。选中的落点自己带查询串时
 * 以它为准，否则沿用请求的查询串。
 */
let warnedTunnelPath = false;

function pickTarget(env, pathname, search, lp = null) {
  const list = landingTargets(env);
  const idx = (Number.isInteger(lp) && lp >= 0 && lp < list.length) ? lp : 0;
  const cfg = list[idx] || null;
  if (!cfg) return null;
  const out = new URL(cfg.toString());
  // v1.15.0：老配置写的是 /tunnel（明文路径，v1.13 起落点已不认）。
  // 这里统一纠正成 /tunnel2，避免「升级 Worker 但忘改 LANDING_URL」直接变哑巴：
  // 那种情况下落点会回一个**明文**错误帧，而客户端在加密模式下解读不了，
  // 用户只能看到一句 InvalidTag。
  if (/\/tunnel\/?$/.test(out.pathname)) {
    out.pathname = out.pathname.replace(/\/?$/, "2");
    if (!warnedTunnelPath) {
      warnedTunnelPath = true;
      console.log("[cfg] LANDING_URL 写的是 /tunnel，已按落点要求改走 /tunnel2（建议直接改配置）");
    }
  }
  if (!out.search && search) out.search = search;
  return { key: "tunnel", url: out.toString(), name: "LANDING_URL" };
}

/* ============================ 打开上游 ============================ */

/**
 * 向落点开一条出站 WS 并等到 open。
 *
 * 必须用构造函数：Workers 里 fetch + Upgrade: websocket 不会真正升级
 * （表现为「连上了但一个字节也不来」）。构造函数无法自定义请求头，
 * 所以令牌一律走首帧报文——正好，透明中继本来就一个字节都不碰。
 */
function openUpstream(url) {
  const ws = new WebSocket(url);
  // 各运行时对「客户端 WS 是否已自动 accept」不一致：已接受时 accept() 抛，未接受时不 accept 收不到 message。
  try {
    ws.accept();
  } catch {}
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      cleanup();
      try { ws.close(); } catch {}
      reject(new Error("open timeout"));
    }, OPEN_TIMEOUT);
    const onOpen = () => { cleanup(); resolve(ws); };
    const onErr = () => { cleanup(); reject(new Error("open error")); };
    const onClose = () => { cleanup(); reject(new Error("closed before open")); };
    function cleanup() {
      clearTimeout(timer);
      try { ws.removeEventListener("open", onOpen); } catch {}
      try { ws.removeEventListener("error", onErr); } catch {}
      try { ws.removeEventListener("close", onClose); } catch {}
    }
    ws.addEventListener("open", onOpen);
    ws.addEventListener("error", onErr);
    ws.addEventListener("close", onClose);
  });
}

/* ============================ 计数（只在 DEBUG_STATS=1 时对外开放） ============================ */

const STATS = { conns: 0, closed: 0, upBytes: 0, downBytes: 0, upQMax: 0, downQMax: 0, trips: 0 };

/* ============================ 中继主体 ============================ */

function bytesOf(d) {
  if (typeof d === "string") return d.length;
  return (d && d.byteLength) || 0;
}

/**
 * 把一条 WS 变成纯管道。返回 101 响应，或在落点不可达时返回 502。
 *
 * 顺序说明：先建 pair 并 accept，再开落点，最后才返回 101。
 *   · 先开落点的话，落点万一「开口即发帧」，那些帧会打到还没有监听器的 WS 上被丢掉；
 *   · 又不能先返回 101 —— 那样落点不可达只能变成「连上后立刻被关」，
 *     客户端拿不到真实原因（现在的 502 带 detail，一眼看清是 5xx 还是配置错）。
 *   所以 pair 先建（客户端此时还没收到 101，不可能发数据），落点开成功后
 *   同步挂监听、再返回 101，两个方向都不会漏帧。
 */
async function relay(req, env, cfg) {
  const hw = num(env.RELAY_HW_BYTES, HW_DEFAULT);
  const t0 = Date.now();

  const pair = new WebSocketPair();
  const client = pair[0];
  const server = pair[1];
  server.accept();

  let up;
  try {
    up = await openUpstream(cfg.url);
  } catch (e) {
    try { server.close(1011, "landing unreachable"); } catch {}
    console.log(`[relay] ${cfg.name} 打不开：${e && e.message ? e.message : e}`);
    return json({
      error: "landing unreachable",
      landing: cfg.name,
      detail: e && e.message ? e.message : String(e),
      tip: "检查 LANDING_URL 是否为 wss://、落点是否在运行",
    }, 502);
  }

  STATS.conns++;          // 落点确实开成功了才计入，否则 open 计数会虚高
  let closed = false;
  let upBytes = 0;
  let downBytes = 0;
  let hb = 0;             // 队列定时采样句柄

  const done = (code, reason, why) => {
    if (closed) return;
    closed = true;
    if (hb) { clearInterval(hb); hb = 0; }
    STATS.closed++;
    STATS.upBytes += upBytes;
    STATS.downBytes += downBytes;
    try { up.close(); } catch {}
    try { server.close(code, reason); } catch {}
    // 一行日志说清「为什么断、走了多少字节、活了多久」，不留悬案。
    console.log(`[relay] ${cfg.key} 结束 code=${code} why=${why} ` +
                `上${upBytes}B 下${downBytes}B ${((Date.now() - t0) / 1000).toFixed(1)}s`);
  };

  /**
   * 队列水位守卫。
   *
   * bufferedAmount 是「已交给运行时、还没发到对端」的字节数，是本链路唯一可得的
   * 内存压力信号。四条规则全部来自实测踩坑，不是拍脑袋：
   *
   * 1. 上/下行必须各记一份计时。原来是共用一个 wetSince，定时采样里先看上行
   *    （99 MiB）、紧接着看下行（0 B），下行那一句「低于低水位就清零」把上行
   *    刚攒起来的计时一起清掉了 —— 于是队列堆到 99 MiB 也没断过。
   *    单看代码完全看不出来，只有把两个方向的实测数字并排放才暴露。
   * 2. 采样要有定时源。只靠 message 回调采样，「一口气灌完然后安静」的形态
   *    之后不会再有消息，守卫一次都不会被调用。实测 setInterval 在 WS 空闲期间
   *    照常触发、且能读到真实队列值，所以用它兜底。
   * 3. 低水位（hw/2）才清零。队列在 hw 上下抖动时，若一次低采样就清零，
   *    连跑 20 s 也攒不出 3 s。
   * 4. 超过 4×hw 立刻断，不等 3 s：这种量级已经不是抖动，是失控。
   */
  const lowMark = hw / 2;
  const hardMark = hw * 4;
  const wet = { up: 0, down: 0 };

  const guard = (q, dir) => {
    if (dir === "up") { if (q > STATS.upQMax) STATS.upQMax = q; }
    else if (q > STATS.downQMax) STATS.downQMax = q;

    if (q <= lowMark) {
      wet[dir] = 0;
      return;
    }
    if (q >= hardMark) {
      STATS.trips++;
      console.log(`[relay] ${cfg.key} ${dir} 队列 ${q}B 超过硬上限 ${hardMark}B，直接断开`);
      return done(1011, "relay queue overflow", `${dir}-hardcap`);
    }
    if (q < hw) return;              // 低水位与水位之间：保持计时，不清零
    const now = Date.now();
    if (!wet[dir]) {
      wet[dir] = now;
      return;
    }
    if (now - wet[dir] >= STALL_MS) {
      STATS.trips++;
      console.log(`[relay] ${cfg.key} ${dir} 队列 ${q}B 超过水位 ${hw}B 且 ${STALL_MS}ms 未回落`);
      done(1011, "relay queue overflow", `${dir}-overflow`);
    }
  };

  // 落点 -> 客户端
  up.addEventListener("message", (ev) => {
    if (closed) return;
    const d = ev.data;
    downBytes += bytesOf(d);
    try {
      server.send(d);          // 原样转发：字符串仍是文本帧，ArrayBuffer 仍是二进制帧
    } catch {
      return done(1011, "client send failed", "down-send");
    }
    guard(server.bufferedAmount, "down");
  });
  up.addEventListener("close", (ev) => done(1010, "landing closed", `up-close:${ev.code}`));
  up.addEventListener("error", () => done(1011, "landing error", "up-error"));

  // 客户端 -> 落点
  server.addEventListener("message", (ev) => {
    if (closed) return;
    const d = ev.data;
    upBytes += bytesOf(d);
    try {
      up.send(d);
    } catch {
      return done(1011, "landing send failed", "up-send");
    }
    guard(up.bufferedAmount, "up");
  });
  server.addEventListener("close", (ev) => done(1000, "client closed", `client-close:${ev.code}`));
  server.addEventListener("error", () => done(1011, "client error", "client-error"));

  /* 独立的采样源：message 回调只在有流量时才有机会跑，而「一口气灌满然后安静」
   * 正是最需要检查的形态。这里每秒把两个方向的队列各看一眼，与流量解耦。 */
  hb = setInterval(() => {
    if (closed) return;
    guard(up.bufferedAmount, "up");
    guard(server.bufferedAmount, "down");
  }, 1000);

  return new Response(null, { status: 101, webSocket: client });
}

/* ============================ 应用层密钥（只服务 /resolve） ============================
 *
 * 数据面已经不经手密钥了，但 /resolve 还要用：客户端拿被污染的 DNS 时，
 * 需要一条可信通道问「这个域名的真实 A 记录」。
 * 复用隧道同一把 AES-GCM 密钥做鉴权——能解开密文即证明持有令牌，
 * 不额外引入第二套凭据。
 *   HKDF-SHA256(salt="tunnel-v2/hkdf-salt", info="aes-128-gcm", len=16)
 *   帧格式 nonce(12) || 密文 || tag(16)
 */
const HKDF_SALT = enc.encode("tunnel-v2/hkdf-salt");
const HKDF_INFO = enc.encode("aes-128-gcm");
const KEY_CACHE = new Map();

async function tunnelKey(env) {
  const tok = env.TUNNEL_TOKEN || "";
  if (!tok) return null;
  const hit = KEY_CACHE.get(tok);
  if (hit) return hit;
  const base = await crypto.subtle.importKey("raw", enc.encode(tok), "HKDF", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey(
    { name: "HKDF", hash: "SHA-256", salt: HKDF_SALT, info: HKDF_INFO },
    base,
    { name: "AES-GCM", length: 128 },
    false,
    ["encrypt", "decrypt"]
  );
  KEY_CACHE.set(tok, key);
  return key;
}

async function seal(key, bytes) {
  const data = typeof bytes === "string" ? enc.encode(bytes) : bytes;
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, data));
  const out = new Uint8Array(12 + ct.length);
  out.set(iv, 0);
  out.set(ct, 12);
  return out;
}

async function unseal(key, buf) {
  const b = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  if (b.length < 28) throw new Error("frame too short");
  return new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv: b.subarray(0, 12) }, key, b.subarray(12)));
}

/* 私网/环回/保留地址：用于过滤 /resolve 的 DNS 结果，防止恶意记录把客户端引向内网。
 * 只判 IP 字面量，域名照常放行。 */
function isPrivateHost(h) {
  const s = String(h || "").toLowerCase().replace(/^\[|\]$/g, "");
  if (!s) return true;
  if (s === "localhost" || s.endsWith(".localhost") ||
      s.endsWith(".internal") || s.endsWith(".local")) return true;
  if (s.includes(":")) return true;
  const parts = s.split(".");
  if (parts.length === 4 && parts.every((x) => /^\d{1,3}$/.test(x))) {
    const n = parts.map(Number);
    if (n.some((v) => v > 255)) return true;
    const [a, b, c] = n;
    if (a === 0 || a === 10 || a === 127 || a >= 224) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 192 && b === 0 && c === 0) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    if (a === 198 && (b === 18 || b === 19)) return true;
  }
  return false;
}

async function resolveEndpoint(req, env) {
  if (req.method !== "POST") return new Response("method not allowed", { status: 405 });
  const key = await tunnelKey(env);
  if (!key) return new Response("需要在 Worker 配置 TUNNEL_TOKEN", { status: 400 });

  if (Number(req.headers.get("content-length") || 0) > 4096) {
    return new Response("payload too large", { status: 413 });
  }

  let host = "";
  try {
    const buf = await req.arrayBuffer();
    if (buf.byteLength > 4096) return new Response("payload too large", { status: 413 });
    host = String(JSON.parse(dec.decode(await unseal(key, new Uint8Array(buf)))).h || "").trim().toLowerCase();
  } catch {
    return new Response("unauthorized", { status: 403 });   // 解不开即鉴权失败
  }

  // 只放行合法主机名：每段 1-63 字符，至少一个点，总长 <= 253
  const label = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
  if (host.length > 253 || !new RegExp(`^${label}(\\.${label})+$`).test(host)) {
    return new Response("bad host", { status: 400 });
  }

  const ips = [];
  for (const ep of [
    `https://dns.google/resolve?name=${encodeURIComponent(host)}&type=A`,
    `https://cloudflare-dns.com/dns-query?name=${encodeURIComponent(host)}&type=A`,
  ]) {
    try {
      const r = await fetch(ep, { headers: { accept: "application/dns-json" } });
      if (!r.ok) continue;
      const j = await r.json();
      for (const a of (j.Answer || [])) {
        if (a.type === 1 && typeof a.data === "string"
            && !ips.includes(a.data) && !isPrivateHost(a.data)) ips.push(a.data);
      }
      if (ips.length) break;   // 第一个解析源拿到结果就够
    } catch { /* 换下一个解析源 */ }
  }

  return new Response(await seal(key, JSON.stringify({ ips })), {
    headers: { "content-type": "application/octet-stream", "cache-control": "no-store" },
  });
}

/* ============================ /direct（Worker 自己出站到目标） ============================
 *
 * 为什么要有这个入口：v1.15.0 的 /tunnel2 是纯中继，**所有**流量都要先到落点再出网。
 * 落点是免费实例，带宽与并发都有限，而一部分目标（Google、GitHub 这类不在 Cloudflare
 * 网段的站）完全可以让 Worker 直接连，省掉落点那一跳。
 *
 * 为什么不能用 /tunnel2 加个参数区分：Worker 在透明中继里**一个字节都不解析**，
 * 它必须先知道目标才能 connect()，而目标就在加密 hello 里 —— 想读就得解密。
 * 所以这必须是**独立入口**，有自己的一套"解一次 hello、之后裸转发"的语义。
 *
 * 三个不可回避的事实（决定了它的适用边界）：
 *   1. connect() 无法连 Cloudflare 自己的 IP 段 -> 托管在 CF 上的站（chatgpt.com、
 *      claude.ai、discord 等）必然失败，会回 err 让客户端降级到落点；
 *   2. 平台限制「TCP socket 不能在全局作用域创建、不能跨请求复用」——
 *      这正是"Worker 无法维持一条常驻隧道"的官方依据，它只能一请求一连接；
 *   3. 目标域名在这里对 Cloudflare 可见（中继模式下不可见）。只对白名单站点启用。
 *
 * 协议：WS 握手后第一帧是 AES-GCM 加密的 {"t":"conn","host":..,"port":..}
 * （解不开即鉴权失败，不等同于公开代理），Worker 回一个加密 ack，
 * 之后双向都是**裸字节**。数据面不再加密，理由：
 *   · HTTPS 流量在隧道里本来就是端到端 TLS 密文，Worker 看不到内容；
 *   · 明文 HTTP 的第一跳（浏览器 -> CF）已经是 TLS 终结，CF 侧本就能看到明文；
 *   · 每帧都解 AES 会把免费版 10ms CPU 打满，这正是 v1.15.0 去掉的东西。
 */

// v1.19.9（C）：12s → 6s。目标 TCP 连不上时不该让客户端盲等：
// 落点侧同样以 6s 首字节/建连为界（tunnel_server.py 的 FIRST_BYTE_S），
// 两端口径一致，客户端最坏等待从「看门狗 14.3s」变成「6s 拿到明确错误」。
const DIRECT_OPEN_TIMEOUT = 6000;
const DIRECT_HW_DEFAULT = 24 * 1024 * 1024;

async function sendSealed(ws, key, obj) {
  try {
    ws.send(await seal(key, JSON.stringify(obj)));
  } catch { /* 对端已断，交给 close 处理 */ }
}

/**
 * 目标合法性：只做「不能是内网/环回/字面量」这一层。
 * Cloudflare 平台自己还会拦一次（私网与 CF 网段都会报
 * "cannot connect to the specified address"），这里只是把明显不该放行的提前挡掉，
 * 并给出可读原因，避免日志里全是平台那句笼统的报错。
 */
function isBadDirectTarget(host, port) {
  if (!(port >= 1 && port <= 65535)) return true;
  if (!host || host.length > 253) return true;
  if (isPrivateHost(host)) return true;
  // 域名/IP 字面量：每段 1-63 字符，至少一个点（与 /resolve 的校验保持一致）
  const label = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
  return !new RegExp(`^${label}(\\.${label})+$`).test(host);
}

/* ---------------------- 公用反代（proxyIP）兜底 · v1.18 ----------------------
 *
 * 要解决的就一件事：/direct 最怕的那两成站点。Cloudflare 平台不允许 Worker
 * connect() 到自己的网段，于是 chatgpt.com、claude.ai、discord.com 这类**托管在
 * Cloudflare 上的站**永远连不上，而它们恰恰是最需要的那批。
 *
 * 绕法是业界现成的（edgetunnel 的 proxyIP）：找一台**不在 Cloudflare 网段**的服务器，
 * 它有 443 端口、并且按 TLS 的 SNI 转发 —— 客户端把 ClientHello 原样发过去，它读到
 * SNI 就知道要连谁，自己不参与 TLS。于是：
 *   · 协议零改动：Worker 只是把「连目标」换成「连反代」，之后裸字节照抄；
 *   · 内容仍然端到端加密（反代只看见 SNI，看不见 HTTP 内容）；
 *   · 代价是**目标域名对反代运营方可见**，且对方随时可能下线。
 * 正因为有代价，这条腿**默认关闭**：不带 ?proxy=1 就完全不碰它。
 *
 * 候选表的来源与取舍：内置几家长期在用的公共反代（cmliussss 系列，edgetunnel 的
 * 默认值同源）。顺序靠前的优先；前面挂了就换下一个，全挂了才报错。
 * 想换一批：给 Worker 加 plain_text 变量 PROXY_IP（逗号/空格分隔），即可覆盖内置表。
 *
 * 为什么只对 443 生效：SNI 反代靠 TLS 的 SNI 决定去向，没有 SNI 的流量（80 端口的
 * 明文 HTTP、任意非 TLS 协议）它没法路由，强行送过去只会得到一个空连接。
 */
/* 2026-12-13 实测（阿里/腾讯 DoH 解析 + 443 探测），内置表据此重排：
 *
 * 域名格式是 **proxyip.<区域码>.cmliussss.net**（区域码在前，不是反的）。
 * 写错成 sg.proxyip.… / us.proxyip.… 会落到 Cloudflare 的泛解析上，
 * 拿到 104.16/172.69/162.158 这类 CF 网段地址 —— Worker 的 connect() 连
 * 自家网段必失败，看起来就像"这台反代挂了"，其实只是域名根本不存在。
 *
 *   proxyip.us.cmliussss.net → 50 个地址，全非 CF 段（165.22.32.120 /
 *                              162.243.115.21 / 162.212.155.85 …，美国机房），
 *                              443 可连。AI 站必须走这里：HK 出口会被 OpenAI
 *                              判成 VPN 直接 403（见下面 wantUS 的注释）。
 *   proxyip.sg.cmliussss.net → 23 个地址（43.156.x / 43.133.x，新加坡），可连。
 *   proxyip.jp.cmliussss.net → 21 个地址（Oracle 日本），部分可连、偏慢。
 *   proxyip.hk.cmliussss.net → 219.76.13.x / 38.190.210.250，可连，但正是
 *                              OpenAI 判「VPN，请关掉再来」的那批 IP，故不内置。
 *   proxyip.cmliussss.net    → 主域名，混合了 HK/KR/JP/US 多国出口，落哪国
 *                              不可控。只作最后兜底，不放在前排。
 *
 * 注意：本机直连这些 IP 做 TLS 握手，chatgpt.com / gemini / api.openai.com
 * 一律 ConnectionReset —— 那是本机来源被拒，**不能**据此判断 Worker 侧结果。
 * 真实可用性只能在部署好的 Worker 里跑 /direct?proxy=1&us=1 验证。
 * 想换一批候选：给 Worker 配 plain_text 变量 PROXY_IP（逗号/空格分隔）。
 */
const DEFAULT_PROXY_IPS = [
  "proxyip.us.cmliussss.net",
  "proxyip.sg.cmliussss.net",
  "proxyip.jp.cmliussss.net",
];
// v1.0.3：4500 -> 3500。直连失败（6s）+ 3 个候选各 3.5s = 16.5s，
// 必须留在客户端 20s 总预算内，否则反代兜底还没来得及试就被客户端取消。
const PROXY_OPEN_TIMEOUT = 3500;
// 上次成功的候选。目的不是"负载均衡"，而是**避免漂移**：不同反代节点的出口 IP
// 分属不同机房与国家，同一个站点连两次却从两地出去，风控很容易判为异常
// （实测 chatgpt 从美国节点 200、从香港节点 403）。优先复用上一次成功的节点，
// 它挂了才换。isolate 级变量，重启即丢，属于"尽力而为"的优化。
let _LAST_PROXY = "";
// v1.23：AI 目标单独记一份「上次成功的美国节点」。两类流量混用一个粘性变量时，
// 非 AI 站先用上香港节点，AI 站就被带着一起粘到香港 —— 正是 6/6 403 的成因。
let _LAST_PROXY_US = "";
// 已知「直连一定被平台拒绝」的目标（CF 托管站）。记住它们，下次直接走反代：
// 一是省一次必然失败的 connect（平台是**并发**连接上限，白试一次也占额度），
// 二是同一时间多条流并行开时能少一半失败重排，避免候选节点被挤到别的机房。
const _DIRECT_REFUSED = new Set();
function _isCfRefusal(msg) {
  return /cannot connect to the specified address|internal error/i.test(String(msg || ""));
}
function _noteRefused(host) {
  if (_DIRECT_REFUSED.size > 500) _DIRECT_REFUSED.clear();
  _DIRECT_REFUSED.add(host);
}

/** 反代候选：env.PROXY_IP 覆盖内置表；显式置空字符串 = 关掉这条腿。
 *
 *  v1.23：wantUS 时把「美国」候选提到最前。
 *  起因是实测：AI 站点走反代必须落在美国节点，香港节点 6/6 被 OpenAI
 *  判成 VPN 直接 403（38.190.210.250 / 219.76.13.167 / 47.239.4.246）。
 *  客户端对 AI 目标会带 ?us=1，这里据此换顺序；没有美国候选就维持原序。
 */
function proxyCandidates(env, wantUS = false) {
  const raw = String((env && env.PROXY_IP) || "").trim();
  let base;
  if (!raw) base = DEFAULT_PROXY_IPS.slice();
  else if (raw === "off" || raw === "0" || raw === "none") base = [];
  else base = raw.split(/[,\s]+/).map((s) => s.trim()).filter(Boolean);
  if (!wantUS || !base.length) return base;
  const isUS = (x) => /(^|[.\-])us([.\-]|$)/i.test(x);
  const us = base.filter(isUS);
  if (!us.length) return base;
  return [...us, ...base.filter((x) => !isUS(x))];
}

/** 依次尝试候选，返回第一台连上的 socket。全失败返回 null（调用方决定怎么报错）。 */
async function openViaProxy(connect, candidates, wantUS = false) {
  const sticky = wantUS ? _LAST_PROXY_US : _LAST_PROXY;
  const ordered = sticky && candidates.includes(sticky)
    ? [sticky, ...candidates.filter((x) => x !== sticky)]
    : candidates;
  for (const item of ordered) {
    const m = /^(.*):(\d+)$/.exec(item);
    const phost = m ? m[1] : item;
    const pport = m ? Number(m[2]) : 443;
    let sock = null;
    try {
      sock = connect({ hostname: phost, port: pport }, { allowHalfOpen: true });
      await Promise.race([
        sock.opened,
        new Promise((_, rej) =>
          setTimeout(() => rej(new Error("proxy open timeout")), PROXY_OPEN_TIMEOUT)),
      ]);
      if (wantUS) _LAST_PROXY_US = item; else _LAST_PROXY = item;
      return { sock, via: item };
    } catch {
      try { if (sock) sock.close(); } catch {}
    }
  }
  return null;
}

async function direct(env, wantProxy, wantUS) {
  const key = await tunnelKey(env);
  if (!key) {
    return json({
      error: "direct 需要 TUNNEL_TOKEN",
      tip: "npx wrangler secret put TUNNEL_TOKEN -c wrangler.worker.toml",
    }, 400);
  }

  // 动态 import：万一运行时不提供该模块，也只让 /direct 返回 501，
  // 绝不能因为一个模块解析失败把 /tunnel2 整条链路带下去。
  let connect = null;
  try {
    ({ connect } = await import("cloudflare:sockets"));
  } catch (e) {
    return json({ error: "当前运行时不支持 cloudflare:sockets", detail: String(e && e.message || e) }, 501);
  }

  const hw = num(env.RELAY_HW_BYTES, DIRECT_HW_DEFAULT);
  const t0 = Date.now();
  const pair = new WebSocketPair();
  const client = pair[0];
  const server = pair[1];
  server.accept();

  let closed = false;
  let sock = null;
  let sw = null;
  let sr = null;
  let backlog = 0;
  let upBytes = 0;
  let downBytes = 0;
  let hb = 0;
  let started = false;

  const done = (code, reason, why) => {
    if (closed) return;
    closed = true;
    if (hb) { clearInterval(hb); hb = 0; }
    try { if (sw) sw.abort().catch(() => {}); } catch {}
    try { if (sock) sock.close().catch(() => {}); } catch {}
    try { server.close(code, reason); } catch {}
    console.log(`[direct] 结束 code=${code} why=${why} ` +
                `上${upBytes}B 下${downBytes}B ${((Date.now() - t0) / 1000).toFixed(1)}s`);
  };

  /* 首帧：加密 hello。解不开 = 没有令牌 = 拒绝。
   * 这里只解这一帧，之后不再碰数据面 —— 与 v1.14「每帧两次 WebCrypto」有本质区别。 */
  const onHello = async (ev) => {
    server.removeEventListener("message", onHello);
    if (closed) return;

    const raw = ev.data;
    if (typeof raw === "string") return done(1008, "bad hello", "hello-text");

    let hello;
    try {
      hello = JSON.parse(dec.decode(await unseal(key, raw)));
    } catch {
      return done(1008, "bad hello", "hello-unseal");
    }

    const host = String(hello.host || "").trim().toLowerCase();
    const port = Number(hello.port);
    if (!hello || hello.t !== "conn" || isBadDirectTarget(host, port)) {
      await sendSealed(server, key, { t: "err", msg: "invalid target" });
      return done(1008, "bad target", "target");
    }

    // v1.18：直连失败不再立刻认输。带了 ?proxy=1 且目标是 443 时，改走公用反代
    // 再试一次 —— 客户端在 ack 之前一个字节都没发（协议规定先 ack 再传数据），
    // 所以这里换一条连接是安全的，不会丢首包。
    let route = "direct";
    let via = "";
    const skipDirect = wantProxy && _DIRECT_REFUSED.has(host);
    try {
      if (skipDirect) throw new Error("known CF-hosted target, skip direct");
      sock = connect({ hostname: host, port }, { allowHalfOpen: true });
      await Promise.race([
        sock.opened,
        new Promise((_, rej) => setTimeout(() => rej(new Error("open timeout")), DIRECT_OPEN_TIMEOUT)),
      ]);
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      if (wantProxy && port === 443) {
        const list = proxyCandidates(env, wantUS);
        if (list.length) {
          const r = await openViaProxy(connect, list, wantUS);
          if (r) {
            sock = r.sock;
            route = "proxyip";
            via = r.via;
            if (_isCfRefusal(msg)) _noteRefused(host);
            console.log(`[direct] 直连 ${host}:${port} 失败（${msg}），改走公用反代 ${via}`);
          }
        }
      }
      if (!sock) {
        // 这里最常见的是 CF 自指拒绝（目标在 CF 网段）。没开 ?proxy=1 时，客户端
        // 据此直接降级落点，不要重试 —— 换边缘 IP 也不会变。
        await sendSealed(server, key, { t: "err", msg: `direct connect failed: ${msg}` });
        return done(1011, "connect failed", "connect");
      }
    }

    await sendSealed(server, key, { t: "ok", peer: `${host}:${port}`, route, proxy: via });
    started = true;
    // 写端必须在挂 message 监听之前拿到：监听里第一条数据就会用它。
    // （第一版漏了这一行，客户端发 TLS ClientHello 时 sw 还是 null，
    //   write 抛异常把整条 WS 带走，表现为 ack 之后立刻断开。）
    sw = sock.writable.getWriter();

    // 目标 -> WS
    sr = sock.readable.getReader();
    (async () => {
      try {
        while (!closed) {
          const { value, done: eof } = await sr.read();
          if (eof) break;
          if (!value || !value.byteLength) continue;
          downBytes += value.byteLength;
          server.send(value);
          // 下行没有背压：慢客户端会把待发队列堆在内存里，超水位就断，别等 OOM。
          if (server.bufferedAmount > hw) {
            return done(1011, "direct backlog", "down-backlog");
          }
        }
      } catch { /* 目标异常关闭，走下面的统一收尾 */ }
      done(1010, "target closed", "down-eof");
    })();

    // WS -> 目标（裸字节）
    server.addEventListener("message", (ev2) => {
      if (closed || !started) return;
      const d = ev2.data;
      if (typeof d === "string" || !d || !d.byteLength) return;
      upBytes += d.byteLength;
      backlog += d.byteLength;
      if (backlog > hw) return done(1011, "direct backlog", "up-backlog");
      // 必须是 Uint8Array：socket.writable 只接受 Uint8Array 或其视图，
      // 直接写 WS 消息给的 ArrayBuffer 会抛 TypeError，整条连接当场断。
      const chunk = new Uint8Array(d);
      // 不 await：WritableStream 内部按调用顺序排队，backlog 就是真实积压量。
      sw.write(chunk).then(
        () => { backlog -= chunk.byteLength; },
        () => { done(1011, "target write failed", "up-write"); }
      );
    });

    server.addEventListener("close", (ev2) => done(1000, "client closed", `client-close:${ev2.code}`));
    server.addEventListener("error", () => done(1011, "client error", "client-error"));

    hb = setInterval(() => {
      if (!closed && server.bufferedAmount > hw) done(1011, "direct backlog", "down-backlog");
    }, 1000);
  };

  server.addEventListener("message", onHello);
  server.addEventListener("close", (ev) => done(1000, "client closed", `pre-hello:${ev.code}`));
  server.addEventListener("error", () => done(1011, "client error", "pre-hello-error"));

  // 先挂监听再返回 101：客户端收到 101 才会发 hello，不会漏帧。
  return new Response(null, { status: 101, webSocket: client });
}

/* ============================ 入口 ============================ */

export default {
  async fetch(req, env) {
    const u = new URL(req.url);
    const p = u.pathname.replace(/\/+$/, "") || "/";

    // 干净解析端点（POST，AEAD 鉴权）
    if (p === "/resolve") return resolveEndpoint(req, env);

    const isWs = (req.headers.get("Upgrade") || "").toLowerCase() === "websocket";

    if (!isWs) {
      // 运行计数：默认关闭。压测与线上排障时设 DEBUG_STATS=1 打开，
      // 里面只有字节数、队列峰值和断开计数，没有任何目标信息。
      if (p === "/stats" && env.DEBUG_STATS === "1") {
        return json({ ...STATS, open: Math.max(0, STATS.conns - STATS.closed) });
      }

      // 能力探测：客户端启动时用它决定要不要启用 L2 自连。
      // 不返回 404 而是明确声明，是为了让新旧版本可以共存——
      // 旧 Worker 没有这个分支，客户端探测到这里拿到 ok:true 的服务信息但没有
      // direct 字段，就会自动保持 L2 关闭，而不是每连接白试一次。
      if (p === "/direct") {
        const cf = req.cf || {};
        return json({
          ok: true,
          direct: true,
          proxyip: true,
          version: "1.23.0",
          colo: cf.colo,
          note: "WebSocket 入口；首帧须为加密 hello，之后为裸字节；?proxy=1 允许直连失败后改走公用反代",
        });
      }

      /* ---- 临时诊断端点（已移除）----
       * 2026-12-04 排查落点令牌不一致时临时加过 /diag（令牌鉴权 + Render services
       * 前缀白名单，用来在本机无法访问 api.render.com 时读取控制面）。问题已修复，
       * 端点已删除，勿再恢复：它本质上是一个可写 Render 环境的代理面。
       */

      // 落点连通性自检：只探配置里那一个地址，不接受用户指定目标（无 SSRF 面）
      if (p === "/health") {
        const cfg = landingUrl(env.LANDING_URL, "LANDING_URL");
        if (!cfg) return json({ ok: false, error: "LANDING_URL 未配置" }, 400);
        const url = cfg.toString().replace(/^wss:/i, "https:").replace(/^ws:/i, "http:");
        const t = Date.now();
        try {
          const r = await Promise.race([
            fetch(url, { method: "GET", headers: { "user-agent": "EdgeCat-health/1.0" } }),
            new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), HEALTH_TIMEOUT)),
          ]);
          return json({ ok: r.ok, status: r.status, ms: Date.now() - t });
        } catch (e) {
          return json({ ok: false, error: e && e.message ? e.message : String(e), ms: Date.now() - t }, 502);
        }
      }

      // 非入口路径：直接 404。以前这里返回 200 的 JSON 自述同时暴露了部署
      // 配置（relay 开关）、带宽水位和反代候选数量，没必要给扫描器看。
      return json({ error: "not found" }, 404);
    }

    // WS：/direct（Worker 自己出站）、/tunnel2（经典隧道）
    // /direct 走独立分支，与中继路径没有任何共享状态：即使它出问题，
    // /tunnel2 的行为也和部署前完全一致。
    if (p === "/direct") {
      // ?proxy=1 才允许走公用反代兜底：默认不带，老客户端与「不想借别人服务器」
      // 的用户行为完全不变。这个开关刻意放在 URL 而不是 hello 里 —— Worker 在
      // ack 之前不解密，光靠查询参数就能决定「失败了要不要改道」。
      const wantProxy = u.searchParams.get("proxy") === "1";
      // ?us=1：目标是 AI 站点，反代候选优先美国节点（香港节点会被 OpenAI 判 VPN）。
      const wantUS = u.searchParams.get("us") === "1";
      return direct(env, wantProxy, wantUS);
    }

    const lpRaw = u.searchParams.get("lp");
    const lp = lpRaw === null ? null : Number.parseInt(lpRaw, 10);
    const cfg = pickTarget(env, u.pathname, u.search, Number.isNaN(lp) ? null : lp);
    if (!cfg) {
      return json({
        error: "relay path not configured",
        path: u.pathname,
        tip: "/tunnel2 需要在 Worker 配置 LANDING_URL",
      }, 503);
    }
    return relay(req, env, cfg);
  },

  /* 定时唤醒落点：Render / Koyeb 一类免费实例 15 分钟无入站流量就休眠，
   * 唤醒要 30–60 秒，用户隔一会儿第一次提问就卡在这一分钟上。
   * 每 10 分钟对每个落点根路径发一次普通 GET，根路径只回一行 JSON，
   * 不走 WS、不建 TCP、不消耗落点带宽。
   * v1.0.3：遍历 LANDING_URLS（旧实现只探 LANDING_URL，多落点时其余实例
   * 照旧睡死）。 */
  async scheduled(event, env, ctx) {
    const targets = landingTargets(env);
    if (!targets.length) return;
    const jobs = targets.map((cfg) => {
      const url = cfg.toString()
        .replace(/^wss:/i, "https:")
        .replace(/^ws:/i, "http:")
        .replace(/\/[^/]*\/?$/i, "/");
      return fetch(url, { method: "GET", headers: { "user-agent": "EdgeCat-keepalive/1.0" } })
        .then((r) => r.text())
        .catch(() => {});
    });
    ctx.waitUntil(Promise.all(jobs));
  },
};

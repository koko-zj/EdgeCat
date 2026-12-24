# -*- coding: utf-8 -*-
"""路由策略：默认直连 + 声明式白名单 + 二段学习表

优先级（自上而下，命中即止）
----------------------------
  1. static_policy 白名单 —— 设计意图，不参与学习（最高）
  2. 学习表 landing —— 必须走二跳落点（在隧道内部**优先判定**）
  3. 学习表 tunnel  —— 需走隧道（内部默认优先 /direct，CF 站自动落点）
  4. 默认：先试直连，失败再走隧道，结论写回学习表

v1.20 变更（用户要求，2026-12-10）
----------------------------------
· 删除 direct 表：默认就是直连，记一张「可直连表」既多余，又和 tunnel 表互斥，
  实测出现 github.com / pypi.org 同时躺在两张互斥表里——「直连成功」的语义
  现在直接用「从 tunnel/landing 表移除」表达，不再单独建表。
· 删除 edge 表：它是「隧道内部可自连」的记忆，属于实现细节。新学习表只记两类
  （landing / tunnel），内部选路默认就是「先试 /direct，CF 站落点」，无需记忆。
  note_edge_ok() 保留方法名兼容调用点，语义改为「从 landing 移到 tunnel」。
· landing 提升为判定层：旧实现里 landing 只影响隧道内部选路，18 个只在 landing
  表里的站会先试一次直连（违反「学习表优先于直连」）。现在 decide() 同时检查
  landing 与 tunnel，命中任一即走隧道。
· 用户可编辑格式：学习表默认落在安装根目录「路由表/学习表.txt」，纯文本两段；
  时间戳放在同目录隐藏文件。找不到 txt 时回退旧 route_learn.json（兼容重装/测试）。

TTL 自愈：landing / tunnel 记录都带时间戳，超过 landing_ttl 后允许一次直连重试；
直连成功就清掉结论，直连失败就重新盖时间戳。60 秒内同一主域只有一个请求去撞，
避免页面内几十条并发一起重试。
"""

from __future__ import annotations

import json
import os
import re
import time

from pathlib import Path

try:
    import static_policy
except Exception:           # 单文件分发时缺模块：退化为无白名单，不阻断启动
    static_policy = None

# ---- 必须走隧道的种子名单（用户指定 + 实测直连不可达） ----
MUST_TUNNEL_SEED = (
    "google.com", "googleapis.com", "gstatic.com", "googleusercontent.com",
    "googlevideo.com", "ggpht.com", "gmail.com", "withgoogle.com",
    "youtube.com", "youtu.be", "ytimg.com", "youtube-nocookie.com",
    "github.com", "githubusercontent.com", "githubassets.com", "github.io",
    "gitlab.io", "bitbucket.org", "sourceforge.net",
    "twitter.com", "x.com", "twimg.com", "t.co",
    "facebook.com", "fbcdn.net", "instagram.com", "cdninstagram.com",
    "whatsapp.com", "whatsapp.net", "telegram.org", "t.me", "telegram.me",
    "discord.com", "discordapp.com", "discord.gg",
    "wikipedia.org", "wikimedia.org", "wiktionary.org",
    "reddit.com", "redd.it", "medium.com",
    "bbc.com", "bbc.co.uk", "nytimes.com", "bloomberg.com", "reuters.com",
    "theguardian.com", "washingtonpost.com", "wsj.com", "economist.com",
    "netflix.com", "spotify.com", "soundcloud.com", "vimeo.com",
    "dropbox.com", "slack.com", "trello.com", "atlassian.com", "figma.com",
    "notion.site", "docker.com", "docker.io", "pypi.org", "python.org",
    "huggingface.co", "kaggle.com", "colab.research.google.com",
)

# ---- 永不学习的域名：探活类，不是用户要看的站 ----
_NO_LEARN = (
    "ipinfo.io", "ipify.org", "ip-api.com", "ipapi.co", "ifconfig.me",
    "icanhazip.com", "ip.sb", "cip.cc", "myip.ipip.net",
    "msftconnecttest.com", "msftncsi.com",
    "lencr.org", "digicert.com", "sectigo.com", "entrust.net",
    "browserleaks.com", "browserleaks.org",
)

_LEARN_FILE = "route_learn.json"          # 旧格式（兼容读取）
_LEARN_TXT = "学习表.txt"                  # 新格式（用户可编辑，权威）
_LEARN_TS = ".学习表_ts.json"              # 新格式的时间戳（内部，用户不用管）
_MAX_ENTRIES = 600
_FLUSH_DEBOUNCE = 2.0
_LANDING_TTL_DEFAULT = 6 * 3600.0
_TUNNEL_TTL_DEFAULT = 6 * 3600.0
_LANDING_RETRY_MIN = 60.0

_SECOND_LEVEL = (
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk",
    "co.jp", "ne.jp", "or.jp", "ac.jp",
    "co.kr", "com.au", "net.au", "co.nz", "co.za", "co.in",
    "com.cn", "net.cn", "org.cn", "gov.cn", "ac.cn",
    "com.hk", "com.tw", "com.sg", "com.tr", "com.pl", "com.es",
    "com.br", "com.mx", "com.ru", "com.ua", "com.vn", "com.ph", "co.id",
)
_MULTI_TENANT = (
    "github.io", "gitlab.io", "pages.dev", "workers.dev", "vercel.app",
    "netlify.app", "onrender.com", "herokuapp.com", "r2.dev",
    "web.app", "firebaseapp.com", "appspot.com", "azurewebsites.net",
)

_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def valid_domain(s: str) -> bool:
    """学习表条目校验：拒绝 URL / 通配符 / 端口 / IP / 控制字符"""
    if not s or len(s) > 253:
        return False
    if any(c in s for c in ("*", "/", ":", " ", "\\", "\t", "\r", "\n")):
        return False
    parts = s.split(".")
    if len(parts) < 2:
        return False
    if not all(_DOMAIN_LABEL.fullmatch(p) for p in parts):
        return False
    if parts[-1].isdigit():
        return False
    return True


def suffix(host: str) -> str:
    """取主域后缀：api.openai.com -> openai.com；www.bbc.co.uk -> bbc.co.uk"""
    h = (host or "").strip().lower().rstrip(".")
    if not h or h.replace(".", "").isdigit() or h.startswith("["):
        return h
    parts = h.split(".")
    for mt in _MULTI_TENANT:
        if h == mt or h.endswith("." + mt):
            return h
    for s2 in _SECOND_LEVEL:
        if h.endswith("." + s2) and len(parts) >= 3:
            return ".".join(parts[-3:])
    if len(parts) >= 3 and parts[-2] in ("co", "com", "net", "org", "gov", "edu", "ac") \
            and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def _match(host: str, table) -> bool:
    """按标签边界匹配"""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    for item in table:
        if h == item or h.endswith("." + item):
            return True
    return False


_LEARN_HEADER = (
    "# 学习表 —— 优先级：白名单 > 本表 > 默认直连",
    "# 程序自动写入，也可以手动编辑；改完 3 秒内自动生效，无需重启。",
    "# [landing] 必须走二跳落点（优先判定）；[tunnel] 需走隧道（内部优先 Worker 自连）。",
    "# 每行一个主域名；# 开头为注释。稳定的站点请搬到 白名单.txt，再从这里删掉。",
)


class RoutePolicy:
    """默认直连 + 声明式白名单 + landing/tunnel 二段学习表。"""

    def __init__(self, base_dir: str | os.PathLike, enabled: bool = True,
                 ai_hosts=(), static=None, landing_ttl: float | None = None,
                 learn_txt: str | None = None) -> None:
        self.enabled = bool(enabled)
        self.base = Path(base_dir).resolve()
        # learn_txt=None 时优先用安装根目录的用户表，找不到再回退旧的 JSON。
        # 必须 resolve()：`HERE` 通常是绝对路径，但测试/手工调用可能传相对路径，
        # 相对路径下 parent.parent 会退化成 '.'，再拼 base 就得到错误路径。
        root = self.base.parent.parent
        if learn_txt is None:
            # 格式按「目录布局」判定，不按「文件是否存在」判定。
            # 发布包故意不带 学习表.txt（里面是上网痕迹，不能随包外发），
            # 若拿文件存在与否选格式，全新安装会永远落回旧 JSON：
            # 界面读的是 路由表/学习表.txt（永远"文件缺失"），
            # 学到的东西却悄悄写进 dist/client/route_learn.json。
            # 「路由表/」目录存在 = 新布局，就该用 txt（首次 flush 自动创建）。
            table_dir = root / "路由表"
            learn_txt = (str(table_dir / _LEARN_TXT) if table_dir.is_dir()
                         else _LEARN_FILE)
        self.path = Path(learn_txt)
        if not self.path.is_absolute():
            self.path = self.base / self.path
        self._is_txt = self.path.suffix.lower() == ".txt"
        self.ts_path = root / "路由表" / _LEARN_TS
        self.ai_hosts = tuple(ai_hosts)
        self.tunnel = list(MUST_TUNNEL_SEED)
        self.landing: list = []
        self._tunnel_set = set(self.tunnel)
        self._landing_set: set = set()
        self.landing_ts: dict[str, float] = {}
        self.tunnel_ts: dict[str, float] = {}
        self._landing_retry: dict[str, float] = {}
        self._tunnel_retry: dict[str, float] = {}
        try:
            ttl = (_TUNNEL_TTL_DEFAULT if landing_ttl is None
                   else max(0.0, float(landing_ttl)))
        except (TypeError, ValueError):
            ttl = _TUNNEL_TTL_DEFAULT
        self.tunnel_ttl = ttl
        try:
            ttl = (_LANDING_TTL_DEFAULT if landing_ttl is None
                   else max(0.0, float(landing_ttl)))
        except (TypeError, ValueError):
            ttl = _LANDING_TTL_DEFAULT
        self.landing_ttl = ttl
        if static is False:
            static = None
        elif static is None and static_policy is not None:
            static = static_policy.load()
        self.static = static
        self._dirty = False
        self._last_flush = 0.0
        self._user_comments: list[str] = []
        self._load()
        # 必须先给 _last_flush 一个基准时间，否则首次 note_* 的 flush()
        # 会因 now - 0 < debounce 被跳过， yet _dirty 被清 -> 学习结果丢失。
        self._last_flush = time.monotonic()
        # 发布包不带 txt（防止随包外发上网痕迹），启动时补一份带表头和
        # 默认种子的骨架：界面上「学习表」一打开就是可编辑的表，而不是
        # "文件缺失"；后续学到新结论直接追加进去。
        if self.enabled and self._is_txt and not self.path.exists():
            self._dirty = True
        self.flush(force=True)

    # ---------------- 持久化 ----------------
    def _prune(self) -> None:
        """淘汰探活噪音与非法条目，就地清干净"""
        dropped = 0
        for table, sset in ((self.tunnel, self._tunnel_set),
                            (self.landing, self._landing_set)):
            for item in list(table):
                if _match(item, _NO_LEARN) or not valid_domain(item):
                    table.remove(item)
                    sset.discard(item)
                    dropped += 1
        if dropped:
            self._dirty = True

    def _add_plain(self, key: str, table: list, sset: set) -> bool:
        if not key or key in sset:
            return False
        table.append(key)
        sset.add(key)
        self._dirty = True
        return True

    def _drop_plain(self, key: str, table: list, sset: set) -> bool:
        if key not in sset:
            return False
        sset.discard(key)
        try:
            table.remove(key)
        except ValueError:
            pass
        self._dirty = True
        return True

    def _load(self) -> None:
        if self._is_txt:
            self._load_txt()
            # txt 还没生成时，把旧包的 route_learn.json 迁移进来：
            # 否则升级到新布局的用户会丢掉之前学到的一整天结论。
            if not self.path.exists():
                self._migrate_legacy_json()
        else:
            self._load_json()
        self._prune()

    def _migrate_legacy_json(self) -> None:
        """首次使用 txt 布局时，尝试吸收 dist/client/route_learn.json。"""
        legacy = self.base / _LEARN_FILE
        if not legacy.is_file():
            return
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
        except Exception:
            return
        moved = 0
        for key in ("tunnel", "landing"):
            target = self.tunnel if key == "tunnel" else self.landing
            sset = self._tunnel_set if key == "tunnel" else self._landing_set
            for item in data.get(key) or []:
                item = str(item).strip().lower()
                if valid_domain(item) and self._add_plain(item, target, sset):
                    moved += 1
        now = time.time()
        for k in self.landing:
            self.landing_ts.setdefault(k, now)
        for k in self.tunnel:
            self.tunnel_ts.setdefault(k, now)
        if moved:
            self._dirty = True
            print(f"[route] 已从旧学习表迁移 {moved} 条到 路由表/学习表.txt",
                  flush=True)

    def _load_txt(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except Exception:
            return
        section = ""
        for line in text.splitlines():
            raw = line.strip()
            if not raw:
                continue
            if raw.startswith("#"):
                if raw not in _LEARN_HEADER:
                    self._user_comments.append(raw)
                continue
            if raw.startswith("[") and raw.endswith("]"):
                section = raw[1:-1].strip().lower()
                continue
            item = raw.lower()
            if not valid_domain(item):
                continue
            if section == "landing":
                self._add_plain(item, self.landing, self._landing_set)
            elif section == "tunnel":
                self._add_plain(item, self.tunnel, self._tunnel_set)
        try:
            ts = json.loads(self.ts_path.read_text(encoding="utf-8"))
            for k, v in (ts.get("landing_ts") or {}).items():
                k = str(k).strip().lower()
                if k in self._landing_set:
                    self.landing_ts[k] = float(v)
            for k, v in (ts.get("tunnel_ts") or {}).items():
                k = str(k).strip().lower()
                if k in self._tunnel_set:
                    self.tunnel_ts[k] = float(v)
        except Exception:
            pass
        # 手工加进 txt 的条目没有时间戳：盖当前时间，让它立刻按「学习表优先」生效。
        # 空时间戳会被判为过期、放行一次直连探测，与用户的优先级要求相反。
        now = time.time()
        for k in self.landing:
            self.landing_ts.setdefault(k, now)
        for k in self.tunnel:
            self.tunnel_ts.setdefault(k, now)

    def _load_json(self) -> None:
        """兼容旧的 route_learn.json：忽略 direct，把 edge 并入 tunnel"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        for key in ("tunnel", "landing"):
            for item in data.get(key) or []:
                item = str(item).strip().lower()
                if valid_domain(item):
                    target = self.tunnel if key == "tunnel" else self.landing
                    sset = self._tunnel_set if key == "tunnel" else self._landing_set
                    self._add_plain(item, target, sset)
        # edge（可走 Worker 自连）在二段模型里就是「需走隧道、不必落点」
        for item in data.get("edge") or []:
            item = str(item).strip().lower()
            if valid_domain(item):
                self._add_plain(item, self.tunnel, self._tunnel_set)
        for key, ts_map, sset in (("tunnel_ts", self.tunnel_ts, self._tunnel_set),
                                  ("landing_ts", self.landing_ts, self._landing_set)):
            for k, v in (data.get(key) or {}).items():
                k = str(k).strip().lower()
                if k in sset:
                    try:
                        ts_map[k] = float(v)
                    except (TypeError, ValueError):
                        pass
        # 同上：无时间戳的旧条目盖当前时间，保证「学习表优先于直连」
        now = time.time()
        for k in self.tunnel:
            self.tunnel_ts.setdefault(k, now)
        for k in self.landing:
            self.landing_ts.setdefault(k, now)

    def flush(self, force: bool = False) -> None:
        if not self.enabled or not self._dirty:
            return
        now = time.monotonic()
        if not force and now - self._last_flush < _FLUSH_DEBOUNCE:
            return
        # 上限裁剪：只裁学习进来的，种子名单始终保留
        for table, sset, keep in ((self.tunnel, self._tunnel_set, len(MUST_TUNNEL_SEED)),
                                  (self.landing, self._landing_set, 0)):
            if len(table) > _MAX_ENTRIES:
                surplus = len(table) - _MAX_ENTRIES
                cut = table[:max(0, surplus - keep)]
                for old in cut:
                    sset.discard(old)
                del table[:len(cut)]
        try:
            if self._is_txt:
                lines = list(_LEARN_HEADER)
                if self._user_comments:
                    lines += [""] + self._user_comments
                lines += ["", "[landing]"] + self.landing[-_MAX_ENTRIES:]
                lines += ["", "[tunnel]"] + self.tunnel[-_MAX_ENTRIES:]
                tmp = self.path.with_suffix(".tmp")
                # 目标目录可能还不存在（发布包故意不带 txt，首次运行才创建）
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.replace(tmp, self.path)
                ts_payload = {
                    "landing_ts": {k: v for k, v in self.landing_ts.items()
                                   if k in self._landing_set},
                    "tunnel_ts": {k: v for k, v in self.tunnel_ts.items()
                                  if k in self._tunnel_set},
                }
                self.ts_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_ts = self.ts_path.with_suffix(".tmp")
                tmp_ts.write_text(json.dumps(ts_payload, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
                os.replace(tmp_ts, self.ts_path)
            else:
                payload = {
                    "version": 5,
                    "tunnel": self.tunnel[-_MAX_ENTRIES:],
                    "landing": self.landing[-_MAX_ENTRIES:],
                    "landing_ts": {k: v for k, v in self.landing_ts.items()
                                   if k in self._landing_set},
                    "tunnel_ts": {k: v for k, v in self.tunnel_ts.items()
                                  if k in self._tunnel_set},
                }
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                os.replace(tmp, self.path)
        except Exception as exc:
            self._dirty = True
            print(f"[route] 学习表写入失败（{type(exc).__name__}），保留脏状态待重试",
                  flush=True)
            return
        self._last_flush = now
        self._dirty = False

    def reload(self) -> None:
        """用户手动改了 txt 后热重载（白名单由调用方另行重建）"""
        self.tunnel = list(MUST_TUNNEL_SEED)
        self.landing = []
        self._tunnel_set = set(self.tunnel)
        self._landing_set = set()
        self.landing_ts.clear()
        self.tunnel_ts.clear()
        self._user_comments = []
        self._load()

    # ---------------- 判定 ----------------
    def _static_action(self, host: str) -> str:
        if not self.enabled or self.static is None:
            return ""
        return self.static.action(host)

    def static_action(self, host: str) -> str:
        return self._static_action(host)

    def _learned_tunnel(self, host: str, *, consume_retry: bool) -> bool:
        """学习表是否要求走隧道；过期时按 60s 闸门放行一次直连重试"""
        key = suffix(host)
        for sset, ts_map, ttl, retry_map in (
                (self._landing_set, self.landing_ts, self.landing_ttl, self._landing_retry),
                (self._tunnel_set, self.tunnel_ts, self.tunnel_ttl, self._tunnel_retry)):
            if not _match(host, sset):
                continue
            ts = ts_map.get(key, 0.0)
            expired = (ttl <= 0) or (not ts) or (time.time() - ts > ttl)
            if not expired:
                return True
            if consume_retry and self._allow_retry(retry_map, key):
                return False
            return True
        return False

    def decide(self, host: str) -> str:
        """返回 'direct' / 'probe' / 'tunnel'

        direct: 白名单要求的强制直连
        probe : 默认策略，先试直连，失败再走隧道
        tunnel: 白名单隧道类或学习表命中——都不试直连
        """
        if not self.enabled:
            return "probe"
        act = self._static_action(host)
        if act:
            if act == static_policy.DIRECT:
                return "direct"
            return "tunnel"
        if _match(host, self.ai_hosts) or _match(host, _NO_LEARN):
            return "tunnel"
        if self._learned_tunnel(host, consume_retry=True):
            return "tunnel"
        return "probe"

    def force_tunnel(self, host: str) -> bool:
        """是否必须先于一切直连分支走隧道（含学习表）"""
        if not self.enabled:
            return False
        if self._static_action(host) in ("tunnel", "landing", "edge"):
            return True
        if _match(host, self.ai_hosts) or _match(host, _NO_LEARN):
            return True
        return self._learned_tunnel(host, consume_retry=False)

    def force_direct(self, host: str) -> bool:
        if not self.enabled or static_policy is None:
            return False
        return self._static_action(host) == static_policy.DIRECT

    # ---------------- 学习 ----------------
    def _allow_retry(self, table: dict, key: str) -> bool:
        now = time.time()
        if len(table) > 512:
            table.clear()
        if now - table.get(key, 0.0) < _LANDING_RETRY_MIN:
            return False
        table[key] = now
        return True

    def _locked_for_learn(self, host: str) -> bool:
        return bool(self._static_action(host))

    def note_direct_ok(self, host: str) -> None:
        """直连成功：清掉 tunnel/landing 结论，回到默认直连。

        这就是「不需要 direct 表」的实现——可直连 = 从绕路表里移除。
        """
        if not self.enabled or _match(host, _NO_LEARN):
            return
        if self._locked_for_learn(host):
            return
        key = suffix(host)
        changed = self._drop_plain(key, self.tunnel, self._tunnel_set)
        changed |= self._drop_plain(key, self.landing, self._landing_set)
        self.tunnel_ts.pop(key, None)
        self.landing_ts.pop(key, None)
        if changed:
            print(f"[route] 学习：{key} 可直连，已清除绕路记录", flush=True)
            self.flush()

    def note_tunnel_ok(self, host: str) -> None:
        """本机直连失败、隧道成功 -> 记住需走隧道"""
        if not self.enabled or _match(host, _NO_LEARN):
            return
        if self._locked_for_learn(host):
            return
        key = suffix(host)
        self.tunnel_ts[key] = time.time()
        if self._add_plain(key, self.tunnel, self._tunnel_set):
            print(f"[route] 学习：{key} 需走隧道，后续直接放行", flush=True)
            self.flush()
        else:
            self._dirty = True

    def note_landing(self, host: str) -> None:
        """确认 /direct 不通或目标在 CF 段 -> 记住只能走二跳落点"""
        if not self.enabled or _match(host, _NO_LEARN):
            return
        if self._locked_for_learn(host):
            return
        key = suffix(host)
        self.landing_ts[key] = time.time()
        if self._add_plain(key, self.landing, self._landing_set):
            print(f"[route] 学习：{key} 只能走落点，后续跳过 /direct", flush=True)
            self.flush()
        else:
            self._dirty = True

    def note_edge_ok(self, host: str) -> None:
        """兼容旧调用点：Worker /direct 成功 -> 从 landing 移到 tunnel。

        新模型里「能自连」= 不需要强制落点，但仍属于隧道大类。
        """
        if not self.enabled or _match(host, _NO_LEARN):
            return
        if self._locked_for_learn(host):
            return
        key = suffix(host)
        changed = self._drop_plain(key, self.landing, self._landing_set)
        self.landing_ts.pop(key, None)
        self.tunnel_ts[key] = time.time()
        changed |= self._add_plain(key, self.tunnel, self._tunnel_set)
        if changed:
            print(f"[route] 学习：{key} 可走 Worker 自连，已取消落点标记", flush=True)
            self.flush()

    def tunnel_route(self, host: str) -> str:
        """已确定走隧道时内部选路：'landing'（二跳落点）/ 'edge'（Worker 自连）/ ''

        学习表两段与内部选路一一对应：landing 段 -> 落点，tunnel 段 -> 自连。
        landing 优先判定（用户要求）；tunnel 段学到自连后能覆盖 force_landing，
        这是「站搬离 CF 后自动回到自连」的自愈入口，不能丢。
        """
        if not self.enabled:
            return ""
        act = self._static_action(host)
        if act == "landing":
            return "landing"
        if act == "edge":
            return "edge"
        if act == "tunnel":
            return ""
        if _match(host, self._landing_set):
            key = suffix(host)
            ts = self.landing_ts.get(key, 0.0)
            expired = (self.landing_ttl <= 0) or (not ts) or \
                      (time.time() - ts > self.landing_ttl)
            if expired and self._allow_retry(self._landing_retry, key):
                return ""
            return "landing"
        if _match(host, self._tunnel_set):
            key = suffix(host)
            ts = self.tunnel_ts.get(key, 0.0)
            expired = (self.tunnel_ttl <= 0) or (not ts) or \
                      (time.time() - ts > self.tunnel_ttl)
            if expired and self._allow_retry(self._tunnel_retry, key):
                return ""
            return "edge"
        return ""

    def stats(self) -> str:
        base = (f"策略=默认直连  白名单={len(self.static.rules) if self.static else 0}"
                f"  学习表：落点 {len(self.landing)} / 隧道 "
                f"{len(self.tunnel) - len(MUST_TUNNEL_SEED)}（种子 {len(MUST_TUNNEL_SEED)}）")
        if self.static is not None and self.enabled:
            return f"{base}\n         {self.static.stats()}"
        return base

# -*- coding: utf-8 -*-
"""国内站点域名表 —— 「策略代理」分流判定用

两个地方共用这份表：
  1. pac_gen.py 生成 bypass.pac（浏览器按 PAC 自己判断，不消耗隧道额度）
  2. tunnel_client.py 的 --bypass-cn 兜底（万一流量还是进了 18888，就地直连）

维护原则：
  · 只放**确实在国内、直连明显更快或必须直连**的域名，宁可漏不可错
  · 误判的代价不对称：把国内站点判成国外 = 变慢 + 烧额度；把国外站点判成国内 = 直接打不开
  · 因此表里只收确定性高的国内服务，海外站点即使有中文版也不收

匹配规则（与 PAC 里的 dnsDomainIs 保持完全一致）：
  host 等于后缀去点后的裸域名，或以「.后缀」结尾
  例：.baidu.com 命中 baidu.com / www.baidu.com / tieba.baidu.com，不命中 fakebaidu.com
"""

from __future__ import annotations

import ipaddress

# 后缀统一带前导点，与 PAC 的 dnsDomainIs(host, ".xxx") 语义对齐
CN_SUFFIXES: tuple[str, ...] = (
    # ---- 国家/地区顶级域 ----
    ".cn", ".com.cn", ".net.cn", ".org.cn", ".gov.cn", ".edu.cn", ".ac.cn",
    # ---- 搜索与门户 ----
    ".baidu.com", ".bdstatic.com", ".bdimg.com", ".hao123.com", ".so.com", ".sogou.com",
    ".360.cn", ".360.com", ".2345.com", ".sina.com.cn", ".sina.cn", ".weibo.com", ".weibo.cn",
    ".sohu.com", ".163.com", ".126.net", ".126.com", ".netease.com", ".ifeng.com", ".phoenix.com",
    ".qq.com", ".tencent.com", ".gtimg.com", ".qpic.cn", ".qlogo.cn", ".weixin.qq.com",
    ".zhihu.com", ".zhimg.com", ".douban.com", ".tieba.com", ".hupu.com", ".tianya.cn",
    # ---- 电商与生活 ----
    ".taobao.com", ".tmall.com", ".alicdn.com", ".alibaba.com", ".aliyun.com", ".alipay.com",
    ".alipayobjects.com", ".1688.com", ".jd.com", ".jd.hk", ".360buyimg.com", ".pinduoduo.com",
    ".yangkeduo.com", ".vip.com", ".suning.com", ".dangdang.com", ".mogujie.com", ".kaola.com",
    ".meituan.com", ".meituan.net", ".dianping.com", ".ele.me", ".sf-express.com", ".yto.net.cn",
    ".zto.com", ".yundaex.com", ".ems.com.cn", ".zhaopin.com", ".51job.com", ".lagou.com",
    ".zhipin.com", ".lianjia.com", ".ke.com", ".anjuke.com", ".fang.com", ".gtja.com",
    # ---- 视频/音乐/直播 ----
    ".youku.com", ".tudou.com", ".iqiyi.com", ".qiyipic.com", ".bilibili.com", ".b23.tv",
    ".hdslb.com", ".bilivideo.com", ".bilivideo.cn", ".mgtv.com", ".wasu.cn", ".le.com",
    ".letv.com", ".kugou.com", ".kuwo.cn", ".xiami.com", ".douyin.com", ".douyinvod.com",
    ".douyinpic.com", ".ixigua.com", ".huya.com", ".douyu.com", ".yy.com", ".zhanqi.tv",
    # ---- 字节系/工具 ----
    ".bytedance.com", ".toutiao.com", ".feishu.cn", ".feishu.net", ".larkoffice.com",
    ".volcengine.com", ".jianying.com", ".capcut.cn",
    # ---- 技术社区 ----
    ".csdn.net", ".cnblogs.com", ".oschina.net", ".gitee.com", ".51cto.com", ".iteye.com",
    ".segmentfault.com", ".juejin.cn", ".infoq.cn", ".linuxidc.com", ".runoob.com",
    ".w3school.com.cn", ".biancheng.net", ".imooc.com", ".ruanyifeng.com",
    # ---- 新闻资讯 ----
    ".people.com.cn", ".xinhuanet.com", ".news.cn", ".thepaper.cn", ".caixin.com", ".yicai.com",
    ".36kr.com", ".huxiu.com", ".tmtpost.com", ".cyzone.cn", ".iheima.com", ".jiemian.com",
    # ---- 游戏 ----
    ".17173.com", ".3dmgame.com", ".gamersky.com", ".duowan.com", ".4399.com", ".7k7k.com",
    ".wandoujia.com", ".taptap.com", ".taptap.cn",
    # ---- 金融 ----
    ".eastmoney.com", ".hexun.com", ".jrj.com.cn", ".cs.com.cn", ".cnstock.com",
    ".10jqka.com.cn", ".xueqiu.com", ".simuwang.com", ".howbuy.com", ".fund.eastmoney.com",
    # ---- 运营商与政务 ----
    ".10086.cn", ".189.cn", ".10010.com", ".chinaunicom.com", ".chinatelecom.com.cn",
    ".12306.cn", ".chinatax.gov.cn", ".12315.cn", ".gov.cn",
    # ---- 云与 CDN ----
    ".qcloud.com", ".myqcloud.com", ".qiniucdn.com", ".qiniu.com", ".bootcss.com",
    ".staticfile.org", ".baidupcs.com", ".alipan.com", ".weiyun.com", ".ctrip.com",
    ".qunar.com", ".ly.com", ".17u.cn", ".tuniu.com", ".autohome.com.cn", ".bitauto.com",
    ".pcauto.com.cn", ".dxy.cn", ".haodf.com", ".chunyuyisheng.com", ".guahao.com",
    # ---- 国内大模型/云服务 ----
    ".bigmodel.cn", ".moonshot.cn", ".baichuan-ai.com", ".sensetime.com", ".iflytek.com",
    ".xfyun.cn", ".minimaxi.com", ".stepfun.com", ".zhipuai.cn", ".modelscope.cn",
)

# 无论哪种模式都强制直连的域名：Cloudflare 自家的控制台与文档站。
#
# 根因：这些域名本身就落在 CF 网络上，由 Worker 去连必然触发 CF 的「自指」限制
# （cannot connect to the specified address），经隧道 100% 返回 502。
# 实测 dash.cloudflare.com 经隧道 502、直连可达（403 是 CF 对 curl 的机器人拦截，
# 浏览器正常）；api 301、developers/www 200。
# 所以「直连」是这些域名唯一有效路径，不是取舍。
ALWAYS_DIRECT_SUFFIXES: tuple[str, ...] = (
    "cloudflare.com",
)

# 私有网段 / 回环：必须直连（走隧道毫无意义且会失败）
_PRIVATE_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
              "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
)


def is_cn_host(host: str) -> bool:
    """域名是否属于国内站点（严格后缀匹配，不会把 fakebaidu.com 判成国内）"""
    if not host:
        return False
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    # 去掉可能的端口残留
    if ":" in h and not h.startswith("["):
        h = h.split(":", 1)[0]
    for suf in CN_SUFFIXES:
        if h == suf[1:] or h.endswith(suf):
            return True
    return False


def is_cf_own_host(host: str) -> bool:
    """是否为 Cloudflare 自家域名（控制台/文档）—— 这类必须直连，隧道必然 502"""
    if not host:
        return False
    h = host.strip().lower().rstrip(".")
    if ":" in h and not h.startswith("["):
        h = h.split(":", 1)[0]
    return any(h == s or h.endswith("." + s) for s in ALWAYS_DIRECT_SUFFIXES)


def is_private_host(host: str) -> bool:
    """私有网段、回环、链路本地地址 —— 一律直连"""
    if not host:
        return False
    h = host.strip().strip("[]").lower()
    if h in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # 单标签主机名（如 nas、router）按内网处理
        return "." not in h
    return any(ip in net for net in _PRIVATE_NETS)


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip().strip("[]"))
        return True
    except ValueError:
        return False


def should_direct(host: str) -> bool:
    """代理层是否应该绕过隧道直接连。

    公网 IP 字面量刻意**不**直连：无法判断归属，判错就是打不开；
    "能通"比"更快"优先，所以交给隧道。
    """
    return is_private_host(host) or is_cf_own_host(host) or is_cn_host(host)


def allowed_direct_under_strict(host: str) -> bool:
    """严格出口下是否仍允许本机直连。

    v1.0.3 加固：严格出口的语义是「任何境外目标都不得从本机真实 IP 出站」。
    此前有两处例外能绕过它：
      · static_policy / config.json 里显式写了 direct 的非国内域名；
      · ALWAYS_DIRECT_SUFFIXES（cloudflare.com）—— 它只是为了绕开 CF 自指限制，
        属于「可达性取舍」，不是国内站。
    这两类在严格出口下一律改走隧道/落点；只有国内域名与私有/回环地址仍允许直连。
    """
    return is_private_host(host) or is_cn_host(host)

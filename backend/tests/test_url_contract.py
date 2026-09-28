"""原生客户端与后端共同依赖的 Python URL 提取契约。"""

import pytest

from app.security import (
    DOUYIN_PUBLIC_DOMAINS,
    TRAILING_PUNCTUATION,
    URL_RE,
    extract_douyin_urls,
)

SHARED_CASES = [
    # 中文标点剥离
    ("https://v.douyin.com/abc。", ["https://v.douyin.com/abc"]),
    ("https://v.douyin.com/abc，", ["https://v.douyin.com/abc"]),
    # 全角右括号不在剥离字符集内（已核对 TRAILING_PUNCTUATION 与 Swift DouyinInput.trailing，均只有半角 )），原文收入
    ("https://v.douyin.com/abc）", ["https://v.douyin.com/abc）"]),
    # 半角右括号在剥离字符集内
    ("https://v.douyin.com/abc)", ["https://v.douyin.com/abc"]),
    # 去重保序（含标点剥离后与裸链接归并）
    (
        "https://v.douyin.com/a。 https://v.douyin.com/b https://v.douyin.com/a",
        ["https://v.douyin.com/a", "https://v.douyin.com/b"],
    ),
    # 非抖音域排除
    ("https://example.com/x", []),
    ("https://example.com/x 和 https://v.douyin.com/y", ["https://v.douyin.com/y"]),
    # http://、www 子域、裸域收入
    ("http://www.douyin.com/video/1", ["http://www.douyin.com/video/1"]),
    ("https://www.douyin.com/video/1", ["https://www.douyin.com/video/1"]),
    ("https://douyin.com/video/1", ["https://douyin.com/video/1"]),
    # 大写 scheme 与主机名收入（两侧均保留原大小写）
    ("HTTPS://V.DOUYIN.COM/video", ["HTTPS://V.DOUYIN.COM/video"]),
    # 相似域排除
    ("https://douyin.com.evil.com/x", []),
    ("https://douyin.com.cn/x", []),
    # 官方分享域收入；相似域排除
    (
        "https://www.iesdouyin.com/share/video/7000000000000000001/",
        ["https://www.iesdouyin.com/share/video/7000000000000000001/"],
    ),
    ("https://iesdouyin.com.evil.com/share/video/1", []),
    ("https://iesdouyin.com.cn/share/video/1", []),
    # 无 scheme 排除
    ("www.douyin.com/video", []),
    # 带用户名口令的抖音 URL 排除，避免凭证进入任务记录
    ("https://user:pass@v.douyin.com/abc", []),
    ("https://v.douyin.com@evil.com/abc", []),
    # 非 http(s) 与控制字符编码排除
    ("javascript:alert(1)", []),
    ("file:///etc/passwd", []),
    ("data:text/html,hi", []),
    ("https://v.douyin.com/abc%0d%0aX:1", []),
    # 带 query 收入；合法百分号序列收入
    (
        "https://v.douyin.com/abc?foo=bar&x=1",
        ["https://v.douyin.com/abc?foo=bar&x=1"],
    ),
    ("https://v.douyin.com/abc%20def", ["https://v.douyin.com/abc%20def"]),
]


@pytest.mark.parametrize("text,expected_py", SHARED_CASES)
def test_shared_url_rules_agree(text: str, expected_py: list[str]) -> None:
    assert extract_douyin_urls(text) == expected_py


def test_markdown_share_link_extracts_only_the_link_destination() -> None:
    text = (
        "9.74 aaa:/ 01/13 p\\@q.Rk :7pm 示例教程-进阶篇 # 示例 # 教程 # 样本 "
        "[https://v.douyin.com/SampleLink01/](https://v.douyin.com/SampleLink01/) "
        "复制此链接，打开Dou音搜索，直接观看视频！"
    )

    assert extract_douyin_urls(text) == ["https://v.douyin.com/SampleLink01/"]


def test_plain_share_texts_extract_short_links_in_order() -> None:
    onboarding = (
        "5.64 z@G.Vl 05/18 :9pm Rxf:/ 示例入职指南 # 示例# 求职# 样本# 新人# 入职  "
        "https://v.douyin.com/Sample-Link02/ 复制此链接，打开Dou音搜索，直接观看视频！"
    )
    gateway = (
        "6.97 :9pm lca:/ g@O.xs 02/01 什么是示例网关？为什么请求不直接访问后端？ "
        "示例网关是放在后端前面的一层服务，它先接收请求，再把请求转交给对应的后端处理。"
        "调用方只看到一个统一入口，并不知道后面有多少个实例。示例网关可以隐藏内部地址、集中做权限检查，"
        "还能统一处理限流、缓存、HTTPS 配置等事务，是示例系统里常见的基础组件。"
        "# 示例 # 教程 # 样本# 网关 # 后端  "
        "https://v.douyin.com/SampleLink03/ 复制此链接，打开Dou音搜索，直接观看视频！"
    )

    assert extract_douyin_urls(onboarding) == ["https://v.douyin.com/Sample-Link02/"]
    assert extract_douyin_urls(gateway) == ["https://v.douyin.com/SampleLink03/"]
    assert extract_douyin_urls(onboarding + "\n" + gateway) == [
        "https://v.douyin.com/Sample-Link02/",
        "https://v.douyin.com/SampleLink03/",
    ]


def test_unparseable_url_candidates_are_skipped() -> None:
    assert extract_douyin_urls("https://[douyin.com") == []
    assert extract_douyin_urls("https://v.douyin.com\u2100x/a") == []
    assert extract_douyin_urls("https://[douyin.com https://v.douyin.com/abc") == [
        "https://v.douyin.com/abc"
    ]


def test_tripwire_python_url_rules() -> None:
    assert URL_RE.pattern == r"https?://[^\s\x1c-\x1f<>\"']+"
    assert TRAILING_PUNCTUATION == "。；，、！？!?,.;:)]}〉》」』"
    assert DOUYIN_PUBLIC_DOMAINS == ("douyin.com", "iesdouyin.com")

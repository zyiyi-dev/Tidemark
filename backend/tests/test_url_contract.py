"""Python 端的分享文案链接提取；两端共用的规则样例在 test_cross_language_contracts。"""

from app.security import extract_video_urls


def test_markdown_share_link_extracts_only_the_link_destination() -> None:
    text = (
        "9.74 aaa:/ 01/13 p\\@q.Rk :7pm 示例教程-进阶篇 # 示例 # 教程 # 样本 "
        "[https://v.douyin.com/SampleLink01/](https://v.douyin.com/SampleLink01/) "
        "复制此链接，打开Dou音搜索，直接观看视频！"
    )

    assert extract_video_urls(text) == ["https://v.douyin.com/SampleLink01/"]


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

    assert extract_video_urls(onboarding) == ["https://v.douyin.com/Sample-Link02/"]
    assert extract_video_urls(gateway) == ["https://v.douyin.com/SampleLink03/"]
    assert extract_video_urls(onboarding + "\n" + gateway) == [
        "https://v.douyin.com/Sample-Link02/",
        "https://v.douyin.com/SampleLink03/",
    ]


def test_unparseable_url_candidates_are_skipped() -> None:
    assert extract_video_urls("https://[douyin.com") == []
    assert extract_video_urls("https://v.douyin.com\u2100x/a") == []
    assert extract_video_urls("https://[douyin.com https://v.douyin.com/abc") == [
        "https://v.douyin.com/abc"
    ]


def test_youtube_and_bilibili_share_texts_extract_their_links() -> None:
    bilibili = "【示例教程：从零开始-哔哩哔哩】 https://b23.tv/AbCdEf1"
    youtube = "看看这个 https://youtu.be/dQw4w9WgXcQ?si=Sample 和 https://www.youtube.com/watch?v=abc123DEF45"
    desktop = "https://www.bilibili.com/video/BV1xx411c7mD/?spm_id_from=333.1007"

    assert extract_video_urls(bilibili) == ["https://b23.tv/AbCdEf1"]
    assert extract_video_urls(youtube) == [
        "https://youtu.be/dQw4w9WgXcQ?si=Sample",
        "https://www.youtube.com/watch?v=abc123DEF45",
    ]
    assert extract_video_urls(desktop) == [desktop]


def test_lookalike_hosts_are_not_video_links() -> None:
    assert extract_video_urls("https://youtube.com.example/watch?v=a https://notbilibili.com/video/1") == []

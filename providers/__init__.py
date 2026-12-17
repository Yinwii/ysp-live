"""直播线路 provider 注册表。

新增一条外部线路只需要在这里加一个模块并实现 resolve(channel_id) -> m3u8 地址。
当前已接入：
  cctv_web  央视官网 tv.cctv.com 标准 HLS 备用线路（无需 Referer/UA，播放器直接可播）
"""
from . import cctv_web

REGISTRY = {
    'cctv_web': cctv_web,
}

__all__ = ['REGISTRY', 'cctv_web']

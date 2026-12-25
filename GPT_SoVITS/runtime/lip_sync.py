"""单角色、桌宠与多角色共用的口型更新节奏。"""

MOUTH_UPDATES_PER_SECOND = 15


def mouth_frame_interval(fps: int) -> int:
    """30、60、120 FPS 分别每 2、4、8 帧取一次振幅。"""
    return max(1, round(fps / MOUTH_UPDATES_PER_SECOND))

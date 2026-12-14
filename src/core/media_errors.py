"""媒体准备过程中可反馈给员工的受控错误。"""


class MediaError(Exception):
    """只携带本地分类以及格式受限的平台错误码。"""

    def __init__(self, code: str, *, provider_code=None):
        self.code = code
        self.provider_code = str(provider_code) if provider_code is not None else None
        super().__init__(code)
